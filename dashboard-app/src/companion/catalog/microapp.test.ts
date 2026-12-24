import { describe, it, expect, beforeEach, afterEach, vi } from 'vitest';
import { render, fireEvent, cleanup } from '@testing-library/svelte';
import { tick } from 'svelte';
import AppHeaderView from './AppHeaderView.svelte';
import AppFooterView from './AppFooterView.svelte';
import SectionView from './SectionView.svelte';
import StatRowView from './StatRowView.svelte';
import TimelineView from './TimelineView.svelte';
import ModalView from './ModalView.svelte';
import { store } from '../store.svelte';
import { transport } from '../transport';
import CardWork from '../CardWork.svelte';
import { HOLD_WAIT_MS } from '../activity';

// F092.1 micro-app adapter tests. Same harness discipline as phase2.test.ts:
// module-singleton store reset per test, transport spied, settle() after
// async click handlers (setTimeout(0) then tick — one alone is not enough).

const SURFACE = 'microapp-test-surface';

async function settle(): Promise<void> {
  await new Promise((r) => setTimeout(r, 0));
  await tick();
}

function seedSurface(
  dataModel: Record<string, unknown>,
  components: Record<string, unknown>[] = [],
) {
  store.reset();
  store.apply(null, {
    version: 'v1.0',
    createSurface: {
      surfaceId: SURFACE,
      catalogId: 'nous-core',
      components,
      dataModel,
      metadata: { extensions: { com_nous_nonce: 'test-nonce' } },
    },
  } as never);
}

/** Outbox seqs are server-issued and monotone: one counter per test. */
let seq = 0;
/** What an ok app.refresh / app.refine response carries: the seq of its
 *  last envelope — the completion revision the footer hands to the store. */
const okSeq = (n: number) => ({ ok: true, message: '', value: { seq: n } });

/** The last envelope a refresh / refine emits — the /meta/composedAt
 *  restamp — arriving on the stream at outbox seq `n`. */
function restamp(n: number, composedAt: string = new Date().toISOString()): void {
  store.apply(n, {
    version: 'v1.0',
    updateDataModel: { surfaceId: SURFACE, path: '/meta', value: { composedAt } },
  } as never);
}

/** A hydration snapshot of the surface (reconnect): not an envelope. */
function snapshot(composedAt: string) {
  return {
    version: 'v1.0',
    createSurface: {
      surfaceId: SURFACE,
      catalogId: 'nous-core',
      components: [],
      dataModel: { meta: { composedAt } },
      metadata: { extensions: { com_nous_nonce: 'test-nonce' } },
    },
  } as never;
}

beforeEach(() => {
  store.reset();
  seq = 0;
});
afterEach(() => {
  // globals:false disables testing-library's automatic cleanup, and the
  // render-result queries bind to document.body — without this, test 1's
  // footer is still mounted when test 2 queries for "refresh".
  cleanup();
  vi.restoreAllMocks();
});

describe('AppHeaderView', () => {
  it('resolves the bound composedAt and renders a fresh stamp', () => {
    seedSurface({ meta: { composedAt: new Date(Date.now() - 5 * 60_000).toISOString() } });
    const { container } = render(AppHeaderView, {
      props: {
        surfaceId: SURFACE,
        comp: {
          id: 'header',
          component: 'AppHeader',
          title: 'Italy — Sep 5-20',
          subtitle: 'departs in 7 days',
          composedAt: { path: '/meta/composedAt' },
          staleAfterS: 3600,
        },
      },
    });

    expect(container.querySelector('h2')?.textContent).toBe('Italy — Sep 5-20');
    expect(container.textContent).toContain('departs in 7 days');
    const stamp = container.querySelector('.stamp')!;
    expect(stamp.textContent).toContain('5m ago');
    expect(stamp.classList.contains('stale')).toBe(false);
  });

  it('degrades the stamp to amber past staleAfterS', () => {
    seedSurface({ meta: { composedAt: new Date(Date.now() - 2 * 3600_000).toISOString() } });
    const { container } = render(AppHeaderView, {
      props: {
        surfaceId: SURFACE,
        comp: {
          id: 'header',
          component: 'AppHeader',
          title: 'T',
          composedAt: { path: '/meta/composedAt' },
          staleAfterS: 3600,
        },
      },
    });

    expect(container.querySelector('.stamp')?.classList.contains('stale')).toBe(true);
  });
});

describe('AppFooterView', () => {
  function renderFooter(refineOptions: unknown = [{ id: 'blockers', label: 'Just the blockers' }]) {
    seedSurface({});
    return render(AppFooterView, {
      props: {
        surfaceId: SURFACE,
        comp: { id: 'footer', component: 'AppFooter', refineOptions, showRefresh: true },
      },
    });
  }

  // F092.2 agent actions — server-stamped buttons that post app.act.
  function renderActionFooter(meta: Record<string, unknown> = {}) {
    seedSurface({ meta });
    return render(AppFooterView, {
      props: {
        surfaceId: SURFACE,
        comp: {
          id: 'footer',
          component: 'AppFooter',
          refineOptions: [],
          showRefresh: false,
          agentActions: [
            { id: 'rebalance', label: 'Rebalance' },
            { id: 'escalate', label: 'Escalate' },
          ],
        },
      },
    });
  }

  it('agent-action buttons post app.act with the actionId', async () => {
    const act = vi
      .spyOn(transport, 'postAction')
      .mockResolvedValue({ ok: true, message: '', resolved: false });
    const { getByText } = renderActionFooter();

    await fireEvent.click(getByText('Rebalance'));
    await settle();

    expect(act).toHaveBeenCalledWith(SURFACE, 'app.act', 'footer', { actionId: 'rebalance' });
  });

  it('a fresh pendingAction disables all agent-action buttons and marks the busy one', async () => {
    const act = vi.spyOn(transport, 'postAction');
    const { getByText } = renderActionFooter({
      pendingAction: { id: 'rebalance', label: 'Rebalance', at: new Date().toISOString() },
    });

    const busy = getByText('Rebalance') as HTMLButtonElement;
    const other = getByText('Escalate') as HTMLButtonElement;
    expect(busy.disabled).toBe(true);
    expect(busy.querySelector('.spin')).not.toBeNull();
    expect(other.querySelector('.spin')).toBeNull();
    expect(other.disabled).toBe(true);
    await fireEvent.click(other);
    await settle();
    expect(act).not.toHaveBeenCalled();
  });

  it('a stale pendingAction re-enables the buttons and renders an honest note', () => {
    // The watcher is in-process and dies with a restart — the timestamp is
    // what keeps a dead watcher from becoming an infinite spinner.
    const staleAt = new Date(Date.now() - 10 * 60 * 1000).toISOString();
    const { getByText, container } = renderActionFooter({
      pendingAction: { id: 'rebalance', label: 'Rebalance', at: staleAt },
    });

    expect((getByText('Rebalance') as HTMLButtonElement).disabled).toBe(false);
    expect(container.querySelector('.stale')).toBeNull();
    expect(render(CardWork, { props: { surfaceId: SURFACE } }).container.textContent).toContain('No update came');
  });

  it('derives the stale window from the stamp timeout_s, not a hardcoded client value', () => {
    // codex P2: the server's freshness guard uses the configurable
    // timeout; a hardcoded client window drifts from any non-default value.
    const twoMinAgo = new Date(Date.now() - 2 * 60 * 1000).toISOString();
    // timeout_s=60: 2 minutes ago is already stale despite the 5-min fallback.
    const short = renderActionFooter({
      pendingAction: { id: 'rebalance', label: 'Rebalance', at: twoMinAgo, timeout_s: 60 },
    });
    expect((short.getByText('Rebalance') as HTMLButtonElement).disabled).toBe(false);
    cleanup();
    // timeout_s=600: 2 minutes ago is still fresh well past nothing.
    const long = renderActionFooter({
      pendingAction: { id: 'rebalance', label: 'Rebalance', at: twoMinAgo, timeout_s: 600 },
    });
    expect((long.getByText('Rebalance') as HTMLButtonElement).disabled).toBe(true);
  });

  it('renders the server-written actionError', () => {
    const { container } = renderActionFooter({
      actionError: 'Rebalance: the action failed',
    });

    expect(container.querySelector('.err')).toBeNull();
    expect(render(CardWork, { props: { surfaceId: SURFACE } }).container.textContent).toContain('the action failed');
  });

  it('refine button calls app.refine with the option id over the RPC channel', async () => {
    const spy = vi.spyOn(transport, 'callAgentFunction').mockResolvedValue(okSeq(1));
    const { getByText } = renderFooter();

    await fireEvent.click(getByText('Just the blockers'));
    await settle();

    expect(spy).toHaveBeenCalledWith(SURFACE, 'app.refine', { id: 'blockers' });
  });

  it('refresh calls app.refresh and close posts the app.close action', async () => {
    const rpc = vi.spyOn(transport, 'callAgentFunction').mockResolvedValue(okSeq(1));
    const act = vi
      .spyOn(transport, 'postAction')
      .mockResolvedValue({ ok: true, message: '', resolved: true });
    const { getByText } = renderFooter([]);

    await fireEvent.click(getByText('refresh'));
    await settle();
    // The refresh's patches land over SSE (its last one restamps composedAt);
    // until then the app is still busy and close stays disabled.
    expect((getByText('close') as HTMLButtonElement).disabled).toBe(true);
    restamp(1);
    await tick();
    // Two-tap confirmation on the destructive close: the first tap ARMS.
    await fireEvent.click(getByText('close'));
    await settle();
    expect(act).not.toHaveBeenCalled();
    await fireEvent.click(getByText('sure? close'));
    await settle();

    expect(rpc).toHaveBeenCalledWith(SURFACE, 'app.refresh', {});
    expect(act).toHaveBeenCalledWith(SURFACE, 'app.close', 'footer', {});
  });

  it('an armed close disarms by itself after the timeout', async () => {
    vi.useFakeTimers();
    const act = vi
      .spyOn(transport, 'postAction')
      .mockResolvedValue({ ok: true, message: '', resolved: true });
    const { getByText } = renderFooter([]);

    await fireEvent.click(getByText('close'));
    expect(getByText('sure? close')).toBeTruthy();
    vi.advanceTimersByTime(4500);
    await tick();
    expect(getByText('close')).toBeTruthy();
    expect(act).not.toHaveBeenCalled();
    vi.useRealTimers();
  });

  it('shows a rejected call once in the bar and stays interactive', async () => {
    vi.spyOn(transport, 'callAgentFunction').mockResolvedValue({
      ok: false,
      message: 'too many calls; slow down',
    });
    const { getByText, container } = renderFooter([]);

    await fireEvent.click(getByText('refresh'));
    await settle();

    expect(container.querySelector('[role="alert"]')).toBeNull();
    const bar = render(CardWork, { props: { surfaceId: SURFACE } });
    expect(bar.container.querySelector('.failed')?.textContent).toContain('too many calls');
    expect((getByText('refresh') as HTMLButtonElement).disabled).toBe(false);
  });

  it('ignores malformed refine options', () => {
    const { container } = renderFooter([{ id: 'ok', label: 'OK' }, { bad: true }, 'junk']);
    expect(container.querySelectorAll('.controls button').length).toBe(3); // ok + refresh + close
  });
});

describe('SectionView', () => {
  it('renders the title and its child component', () => {
    seedSurface({}, [{ id: 'body', component: 'Text', text: 'Flight details here' }]);
    const { container } = render(SectionView, {
      props: {
        surfaceId: SURFACE,
        comp: { id: 'sec1', component: 'Section', title: 'Flights', child: 'body' },
      },
    });

    expect(container.querySelector('h3')?.textContent).toBe('Flights');
    expect(container.textContent).toContain('Flight details here');
    expect(container.querySelector('.chip')).toBeNull();
  });

  it('marks model-supplied sections amber with a chip', () => {
    seedSurface({}, [{ id: 'body', component: 'Text', text: 'x' }]);
    const { container } = render(SectionView, {
      props: {
        surfaceId: SURFACE,
        comp: {
          id: 'sec1',
          component: 'Section',
          title: 'Where you sleep',
          child: 'body',
          provenance: 'model',
        },
      },
    });

    expect(container.querySelector('.app-section')?.classList.contains('model')).toBe(true);
    expect(container.querySelector('.chip')?.textContent).toBe('model-supplied');
  });
});

describe('StatRowView', () => {
  it('renders its StatTile children through the walker', () => {
    seedSurface({}, [
      { id: 't1', component: 'StatTile', label: 'Days out', value: '7' },
      { id: 't2', component: 'StatTile', label: 'Booked', value: '5/5' },
    ]);
    const { container } = render(StatRowView, {
      props: {
        surfaceId: SURFACE,
        comp: { id: 'stats', component: 'StatRow', children: ['t1', 't2'] },
      },
    });

    expect(container.textContent).toContain('Days out');
    expect(container.textContent).toContain('5/5');
  });
});

describe('ModalView', () => {
  // codex P2 on #626: the compose prompt advertises Text/Icon triggers,
  // which render non-focusable elements — so the wrapper itself must be a
  // keyboard-operable button, or modal-only detail is pointer-only.
  function renderModal() {
    seedSurface({}, [
      { id: 'mt', component: 'Text', text: 'details' },
      { id: 'mc', component: 'Text', text: 'the long detail' },
    ]);
    return render(ModalView, {
      props: {
        surfaceId: SURFACE,
        comp: { id: 'm', component: 'Modal', trigger: 'mt', content: 'mc' },
      },
    });
  }

  it('exposes the trigger as a focusable button with dialog semantics', () => {
    const { container } = renderModal();
    const trigger = container.querySelector('.trigger');
    expect(trigger?.getAttribute('role')).toBe('button');
    expect(trigger?.getAttribute('tabindex')).toBe('0');
    expect(trigger?.getAttribute('aria-haspopup')).toBe('dialog');
  });

  it('names a text trigger from its contents and a nameless one via fallback', async () => {
    // codex P2 round 2 on #626: an Icon trigger renders an aria-hidden SVG,
    // leaving a focusable button with NO accessible name. Fallback label
    // fires only when contents provide none — a Text trigger keeps its own
    // words as the name (a static aria-label would override them).
    const { container } = renderModal();
    await settle();
    expect(container.querySelector('.trigger')?.getAttribute('aria-label')).toBeNull();

    cleanup();
    seedSurface({}, [
      { id: 'mt', component: 'Icon', name: 'info' },
      { id: 'mc', component: 'Text', text: 'the long detail' },
    ]);
    const nameless = render(ModalView, {
      props: {
        surfaceId: SURFACE,
        comp: { id: 'm', component: 'Modal', trigger: 'mt', content: 'mc' },
      },
    });
    await settle();
    expect(nameless.container.querySelector('.trigger')?.getAttribute('aria-label')).toBe(
      'Show details',
    );
  });

  it('recomputes the fallback label when bound trigger text changes', async () => {
    // codex round-3 on #626: a data-bound Text trigger can resolve from
    // empty to populated via updateDataModel without comp changing — the
    // label logic watches the DOM, not just the component reference.
    seedSurface({ label: '' }, [
      { id: 'mt', component: 'Text', text: { path: '/label' } },
      { id: 'mc', component: 'Text', text: 'the long detail' },
    ]);
    const { container } = render(ModalView, {
      props: {
        surfaceId: SURFACE,
        comp: { id: 'm', component: 'Modal', trigger: 'mt', content: 'mc' },
      },
    });
    await settle();
    const trigger = container.querySelector('.trigger');
    expect(trigger?.getAttribute('aria-label')).toBe('Show details');

    store.apply(2, {
      updateDataModel: { surfaceId: SURFACE, path: '/label', value: 'Trip details' },
    } as never);
    await settle();
    expect(trigger?.getAttribute('aria-label')).toBeNull();
  });

  it('opens by key when the trigger is a picture, and is named by it', async () => {
    seedSurface({}, [
      { id: 'mt', component: 'Image', url: '/a.png', description: 'A trip' },
      { id: 'mc', component: 'Text', text: 'the long detail' },
    ]);
    const { container } = render(ModalView, {
      props: {
        surfaceId: SURFACE,
        comp: { id: 'm', component: 'Modal', trigger: 'mt', content: 'mc' },
      },
    });
    await settle();
    const trigger = container.querySelector('.trigger')!;
    expect([trigger.getAttribute('role'), trigger.getAttribute('tabindex')]).toEqual(['button', '0']);
    expect(trigger.getAttribute('aria-label')).toBeNull();
    await fireEvent.keyDown(trigger, { key: 'Enter' });
    expect(container.textContent).toContain('the long detail');
  });

  it('defers keyboard semantics to an interactive trigger child', async () => {
    // codex round-4 on #626: a Button trigger (legal outside micro-apps)
    // is itself a keyboard control — its key activation synthesizes a
    // click that bubbles to the wrapper's onclick. The wrapper stamping
    // role/tabindex on top would nest two controls, and preventDefault on
    // the bubbled keydown would suppress the button's own action.
    seedSurface({}, [
      {
        id: 'mt',
        component: 'Button',
        child: 'bl',
        action: { event: { name: 'x', context: {} } },
      },
      { id: 'bl', component: 'Text', text: 'Open' },
      { id: 'mc', component: 'Text', text: 'the long detail' },
    ]);
    const { container } = render(ModalView, {
      props: {
        surfaceId: SURFACE,
        comp: { id: 'm', component: 'Modal', trigger: 'mt', content: 'mc' },
      },
    });
    await settle();
    const trigger = container.querySelector('.trigger');
    expect(trigger?.getAttribute('role')).toBeNull();
    expect(trigger?.getAttribute('tabindex')).toBeNull();
    expect(trigger?.getAttribute('aria-label')).toBeNull();

    // Keydown on the child button must NOT be intercepted by the wrapper:
    // not prevented, and the modal does not open from the raw keydown.
    const childButton = container.querySelector('button') as HTMLElement;
    const notPrevented = await fireEvent.keyDown(childButton, { key: 'Enter' });
    await settle();
    expect(notPrevented).toBe(true);
    expect(container.textContent).not.toContain('the long detail');

    // The button's (synthesized) click bubbles to the wrapper and opens.
    await fireEvent.click(childButton);
    await settle();
    expect(container.textContent).toContain('the long detail');
  });

  it('opens on Enter and Space, not just click', async () => {
    for (const key of ['Enter', ' ']) {
      cleanup();
      const { container } = renderModal();
      const trigger = container.querySelector('.trigger') as HTMLElement;
      expect(container.textContent).not.toContain('the long detail');
      await fireEvent.keyDown(trigger, { key });
      await settle();
      expect(container.textContent).toContain('the long detail');
    }
  });
});

describe('TimelineView', () => {
  it('renders time-ordered items and highlights flagged rows', () => {
    seedSurface({
      stays: [
        { at: 'Sep 5', label: 'Venice', detail: '2 nights' },
        { at: 'Sep 7', label: 'GAP — nothing booked', flag: true },
      ],
    });
    const { container } = render(TimelineView, {
      props: {
        surfaceId: SURFACE,
        comp: { id: 'tl', component: 'Timeline', items: { path: '/stays' } },
      },
    });

    const rows = container.querySelectorAll('li');
    expect(rows.length).toBe(2);
    expect(rows[0].textContent).toContain('Venice');
    expect(rows[1].classList.contains('flag')).toBe(true);
  });

  it('a flagged row says so in words to a screen reader (its dot and colour are visual only; PR 6 list for PR 7)', () => {
    seedSurface({
      stays: [
        { at: 'Sep 5', label: 'Venice', detail: '2 nights' },
        { at: 'Sep 7', label: 'GAP: nothing booked', flag: true },
      ],
    });
    const { container } = render(TimelineView, {
      props: {
        surfaceId: SURFACE,
        comp: { id: 'tl', component: 'Timeline', items: { path: '/stays' } },
      },
    });
    const rows = container.querySelectorAll('li');
    expect(rows[0].querySelector('.sr-only')).toBeNull();
    const word = rows[1].querySelector('.sr-only');
    expect(word?.textContent).toBe('Flagged: ');
    expect(rows[1].querySelector('.body')?.textContent?.startsWith('Flagged: GAP')).toBe(true);
  });

  it('resolves non-array data to no rows, never throws', () => {
    seedSurface({});
    const { container } = render(TimelineView, {
      props: {
        surfaceId: SURFACE,
        comp: { id: 'tl', component: 'Timeline', items: { path: '/missing' } },
      },
    });

    expect(container.querySelectorAll('li').length).toBe(0);
  });
});


// ---------------------------------------------------------------------------
// F092.4 activity indicator — header stamp, rail, pressed control, dimming
// ---------------------------------------------------------------------------

describe('activity indicator', () => {
  function renderWork(meta: Record<string, unknown> = {}) {
    seedSurface({ meta: { composedAt: new Date().toISOString(), ...meta } });
    return render(CardWork, { props: { surfaceId: SURFACE } });
  }

  it('a refresh shows one live announcement, a running clock and a track', async () => {
    const { container } = renderWork();
    // The live region exists BEFORE anything happens (a region inserted
    // together with its first message is not reliably announced) and
    // starts silent.
    const live = container.querySelector('[role="status"]')!;
    expect(live.getAttribute('aria-live')).toBe('polite');
    expect(live.textContent).toBe('');
    expect(container.querySelector('.track')).toBeNull();

    store.beginActivity(SURFACE, 'refresh', 'refresh');
    await tick();

    const stamp = container.querySelector('.work-bar.working')!;
    expect(stamp.textContent).toContain('Refreshing');
    expect(stamp.textContent).toMatch(/[0-9]+s/);
    expect(container.querySelector('.track')).not.toBeNull();
    // The transition is announced once, by the same persistent region; the
    // ticking elapsed value is outside it, and the visible stamp is hidden
    // from assistive tech so the words are not read twice.
    expect(container.querySelector('[role="status"]')).toBe(live);
    expect(live.textContent).toBe('Refreshing. Nous is working');
    expect(live.querySelector('.elapsed')).toBeNull();
    expect(stamp.querySelector('.elapsed')?.getAttribute('aria-hidden')).toBe('true');
  });

  it('a refine names what is happening, and success flashes then returns the stamp', async () => {
    const { container } = renderWork();
    store.beginActivity(SURFACE, 'refine', 'blockers');
    await tick();
    expect(container.querySelector('.work-bar.working')?.textContent).toContain('Rethinking the layout');

    store.endActivity(SURFACE, true);
    await tick();
    expect(container.querySelector('.track')).toBeNull();
    expect(container.querySelector('.work-bar.done')?.textContent).toContain('Updated');
    expect(container.querySelector('[role="status"]')?.textContent).toBe('Updated');

    // A failed call must not claim an update.
    store.beginActivity(SURFACE, 'refresh', 'refresh');
    store.endActivity(SURFACE, false);
    await tick();
    expect(container.querySelector('.work-bar.done')).toBeNull();
    expect(container.querySelector('[role="status"]')?.textContent).toBe('');
  });

  it('a fresh agent-action stamp is "Rebalance" with elapsed time only, and reports a missing update when stale', async () => {
    const at = new Date(Date.now() - 125_000).toISOString();
    const { container } = renderWork({ pendingAction: { id: 'rebalance', label: 'Rebalance', at, timeout_s: 300 } });
    const stamp = container.querySelector('.work-bar.working')!;
    expect(stamp.textContent).toContain('Rebalance');
    expect(stamp.textContent).toContain('2m 0');
    expect(stamp.textContent).not.toContain('of');
    expect(container.querySelector('.track')).not.toBeNull();

    cleanup();
    const staleAt = new Date(Date.now() - 10 * 60_000).toISOString();
    const stale = renderWork({ pendingAction: { id: 'rebalance', label: 'Rebalance', at: staleAt } });
    expect(stale.container.querySelector('.track')).toBeNull();
    expect(stale.container.querySelector('.work-bar.failed')?.textContent).toContain('No update came');
    expect(stale.container.querySelector('[role="status"]')?.textContent).toContain('No update came');
  });

  it('an agent action completes when the app is recomposed after the tap', async () => {
    const at = new Date(Date.now() - 5_000).toISOString();
    const { container } = renderWork({ pendingAction: { id: 'rebalance', label: 'Rebalance', at, timeout_s: 300 } });
    expect(container.querySelector('.work-bar.working')).not.toBeNull();

    // The recompose replaces /meta wholesale: the stamp is gone AND
    // composedAt has moved past the tap.
    store.apply(null, {
      version: 'v1.0',
      updateDataModel: { surfaceId: SURFACE, path: '/meta', value: { composedAt: new Date().toISOString() } },
    } as never);
    await tick();
    expect(container.querySelector('.work-bar.done')?.textContent).toContain('Updated');
    expect(container.querySelector('[role="status"]')?.textContent).toBe('Updated');
  });

  it('a late recompose after the stamp went stale still counts as the update', async () => {
    const at = new Date(Date.now() - 10 * 60_000).toISOString();
    const { container } = renderWork({ pendingAction: { id: 'rebalance', label: 'Rebalance', at, timeout_s: 300 } });
    expect(container.querySelector('.work-bar.failed')).not.toBeNull();

    store.apply(null, {
      version: 'v1.0',
      updateDataModel: { surfaceId: SURFACE, path: '/meta', value: { composedAt: new Date().toISOString() } },
    } as never);
    await tick();
    expect(container.querySelector('.work-bar.done')?.textContent).toContain('Updated');
  });

  it('completion survives the dedup replacement that destroys and remounts the header', async () => {
    const at = new Date(Date.now() - 5_000).toISOString();
    const header0 = renderWork({ pendingAction: { id: 'rebalance', label: 'Rebalance', at, timeout_s: 300 } });
    expect(header0.container.querySelector('.work-bar.working')).not.toBeNull();
    expect(store.tappedAt[SURFACE]).toBe(Date.parse(at));

    // service.py delivers a successful recompose as deleteSurface +
    // createSurface for the same id. The feed is keyed by id, so the
    // header is destroyed in between. Let its effect observe the absent
    // surface before it dies: nothing may be forgotten there.
    store.apply(null, { version: 'v1.0', deleteSurface: { surfaceId: SURFACE } } as never);
    await tick();
    expect(store.tappedAt[SURFACE]).toBe(Date.parse(at));
    cleanup();

    store.apply(null, {
      version: 'v1.0',
      createSurface: {
        surfaceId: SURFACE,
        catalogId: 'nous-core',
        components: [],
        dataModel: { meta: { composedAt: new Date().toISOString() } },
        metadata: { extensions: { com_nous_nonce: 'rotated-nonce' } },
      },
    } as never);
    const header1 = render(CardWork, { props: { surfaceId: SURFACE } });
    await tick();
    expect(header1.container.querySelector('.work-bar.done')?.textContent).toContain('Updated');
    expect(store.tappedAt[SURFACE]).toBeUndefined();
  });

  it('a recompose that lands while the app is off screen is timestamped on arrival, not on the next mount', async () => {
    const at = new Date(Date.now() - 5_000).toISOString();
    renderWork({ pendingAction: { id: 'rebalance', label: 'Rebalance', at, timeout_s: 300 } });
    // The user focuses another surface: this header is unmounted.
    cleanup();

    store.apply(null, { version: 'v1.0', deleteSurface: { surfaceId: SURFACE } } as never);
    store.apply(null, {
      version: 'v1.0',
      createSurface: {
        surfaceId: SURFACE,
        catalogId: 'nous-core',
        components: [],
        dataModel: { meta: { composedAt: new Date().toISOString() } },
        metadata: { extensions: { com_nous_nonce: 'rotated-nonce' } },
      },
    } as never);
    // Completion was recorded when the envelope arrived …
    expect(store.doneAt[SURFACE]).toBeGreaterThan(Date.now() - 1_000);
    expect(store.tappedAt[SURFACE]).toBeUndefined();

    // … so coming back later finds an ordinary stamp, not "Updated".
    store.doneAt[SURFACE] -= 60_000;
    const { container } = render(CardWork, { props: { surfaceId: SURFACE } });
    expect(container.querySelector('.work-bar.done')).toBeNull();
  });

  it('a failed agent action never reads as updated: the watcher clears the stamp without recomposing', async () => {
    const composedAt = new Date(Date.now() - 60_000).toISOString();
    const at = new Date(Date.now() - 5_000).toISOString();
    const { container } = renderWork({
      composedAt,
      pendingAction: { id: 'rebalance', label: 'Rebalance', at, timeout_s: 300 },
    });
    expect(container.querySelector('.work-bar.working')).not.toBeNull();

    // actions.py clears the stamp FIRST and writes actionError in a second
    // envelope. Neither state is a success: composedAt never moved.
    store.apply(null, {
      version: 'v1.0',
      updateDataModel: { surfaceId: SURFACE, path: '/meta/pendingAction', value: null },
    } as never);
    await tick();
    expect(container.querySelector('.work-bar.working')).toBeNull();
    expect(container.querySelector('.track')).toBeNull();
    expect(container.querySelector('.work-bar.done')).toBeNull();

    store.apply(null, {
      version: 'v1.0',
      updateDataModel: { surfaceId: SURFACE, path: '/meta/actionError', value: 'Rebalance: the action failed' },
    } as never);
    await tick();
    expect(container.querySelector('.work-bar.done')).toBeNull();
    expect(container.querySelector('[role="status"]')?.textContent).toContain('Rebalance: the action failed');
    expect(container.querySelector('.work-bar.failed')).not.toBeNull();
  });

  it('the pressed refresh control carries a spinner and a present-tense label while its call runs', async () => {
    let finish!: (v: { ok: boolean; message: string; value?: unknown }) => void;
    vi.spyOn(transport, 'callAgentFunction').mockImplementation(
      () => new Promise((resolve) => (finish = resolve)),
    );
    seedSurface({});
    const { getByText, container } = render(AppFooterView, {
      props: {
        surfaceId: SURFACE,
        comp: { id: 'footer', component: 'AppFooter', refineOptions: [], showRefresh: true },
      },
    });

    await fireEvent.click(getByText('refresh'));
    await tick();
    expect(store.activity[SURFACE]?.kind).toBe('refresh');
    const pressed = getByText('Refreshing') as HTMLButtonElement;
    expect(pressed.querySelector('.spin')).not.toBeNull();
    expect(pressed.classList.contains('pressed')).toBe(true);

    finish(okSeq(1));
    await settle();
    // The response alone is not the end: the patches are still in flight.
    expect(store.activity[SURFACE]?.holdFor).toBe('model');
    expect(getByText('Refreshing').querySelector('.spin')).not.toBeNull();
    restamp(1);
    await tick();
    expect(store.activity[SURFACE]).toBeUndefined();
    expect(store.doneAt[SURFACE]).toBeGreaterThan(0);
    expect(container.querySelector('.spin')).toBeNull();
    expect((getByText('refresh') as HTMLButtonElement).disabled).toBe(false);
  });

  it('a refresh whose patches landed before its response ends on the response, as a success', async () => {
    let finish!: (v: { ok: boolean; message: string; value?: unknown }) => void;
    vi.spyOn(transport, 'callAgentFunction').mockImplementation(
      () => new Promise((resolve) => (finish = resolve)),
    );
    seedSurface({ meta: { composedAt: new Date(Date.now() - 60_000).toISOString() } });
    const { getByText } = render(AppFooterView, {
      props: {
        surfaceId: SURFACE,
        comp: { id: 'footer', component: 'AppFooter', refineOptions: [], showRefresh: true },
      },
    });
    await fireEvent.click(getByText('refresh'));
    await tick();
    // SSE first (the usual order): a source patch, then the restamp.
    store.apply(null, { version: 'v1.0', updateDataModel: { surfaceId: SURFACE, path: '/summary', value: { n: 1 } } } as never);
    expect(store.activity[SURFACE]?.kind).toBe('refresh');
    restamp(1);
    // Still held — nothing has said ok yet.
    expect(store.activity[SURFACE]?.kind).toBe('refresh');

    finish(okSeq(1));
    await settle();
    expect(store.activity[SURFACE]).toBeUndefined();
    expect(store.doneAt[SURFACE]).toBeGreaterThan(0);
  });

  it('a refresh held for its patches is bounded, and a timeout claims no update', async () => {
    vi.useFakeTimers();
    try {
      vi.spyOn(transport, 'callAgentFunction').mockResolvedValue(okSeq(1));
      seedSurface({ meta: { composedAt: new Date().toISOString() } });
      const { getByText } = render(AppFooterView, {
        props: { surfaceId: SURFACE, comp: { id: 'footer', component: 'AppFooter', refineOptions: [], showRefresh: true } },
      });
      await fireEvent.click(getByText('refresh'));
      await vi.advanceTimersByTimeAsync(0);
      await tick();
      expect(store.activity[SURFACE]?.holdFor).toBe('model');

      await vi.advanceTimersByTimeAsync(HOLD_WAIT_MS + 1);
      await tick();
      expect(store.activity[SURFACE]).toBeUndefined();
      expect(store.doneAt[SURFACE]).toBeUndefined();
      expect((getByText('refresh') as HTMLButtonElement).disabled).toBe(false);
    } finally {
      vi.useRealTimers();
    }
  });

  it('a second refresh completing in the same second as the first still completes on its restamp', async () => {
    vi.spyOn(transport, 'callAgentFunction')
      .mockResolvedValueOnce(okSeq(1))
      .mockResolvedValueOnce(okSeq(2));
    seedSurface({ meta: { composedAt: new Date(Date.now() - 60_000).toISOString() } });
    const footer = { id: 'footer', component: 'AppFooter', refineOptions: [], showRefresh: true };
    const { getByText } = render(AppFooterView, { props: { surfaceId: SURFACE, comp: footer } });
    // The server stamps composedAt at SECOND precision: both refreshes
    // land in this one, so their restamps carry the identical string.
    const second = new Date().toISOString().replace(/\.\d{3}Z$/, '+00:00');

    await fireEvent.click(getByText('refresh'));
    await settle();
    restamp(1, second);
    await tick();
    expect(store.activity[SURFACE]).toBeUndefined();
    const firstDone = store.doneAt[SURFACE];
    expect(firstDone).toBeGreaterThan(0);

    await fireEvent.click(getByText('refresh'));
    await settle();
    // The response is back, its restamp is not: held.
    expect(store.activity[SURFACE]?.holdFor).toBe('model');
    restamp(2, second);
    await tick();
    // The envelope's seq is the arrival — its value being unchanged must
    // not hold the record for HOLD_WAIT_MS and release it flashless.
    expect(store.activity[SURFACE]).toBeUndefined();
    expect(store.doneAt[SURFACE]).toBeGreaterThanOrEqual(firstDone);
  });

  it('a reconnect snapshot completes a held refresh once its watermark covers the response seq — same second-precision stamp or not', () => {
    const stamp = new Date().toISOString().replace(/\.\d{3}Z$/, '+00:00');
    seedSurface({ meta: { composedAt: stamp } });
    const token = store.beginActivity(SURFACE, 'refresh', 'refresh');
    // The response names the seq of its last envelope; the connection
    // drops before that envelope arrives.
    expect(store.holdForModel(SURFACE, token, 7)).toBe(true);

    // Reconnect mid-refresh: the snapshot predates the commit (watermark
    // 6) — nothing has arrived, the record stays held and locked.
    store.resync();
    store.apply(null, snapshot(stamp));
    store.setSurfaceUpto(SURFACE, 6);
    store.pruneAbsent(new Set([SURFACE]));
    expect(store.activity[SURFACE]?.holdFor).toBe('model');
    expect(store.doneAt[SURFACE]).toBeUndefined();

    // Reconnect after the commit: the snapshot carries the refreshed data
    // under the SAME second-precision composedAt, and its watermark (7)
    // suppresses the /meta envelope, so no envelope will ever say so — the
    // watermark is the evidence, and it is exact.
    store.resync();
    store.apply(null, snapshot(stamp));
    store.setSurfaceUpto(SURFACE, 7);
    store.pruneAbsent(new Set([SURFACE]));
    expect(store.activity[SURFACE]).toBeUndefined();
    expect(store.doneAt[SURFACE]).toBeGreaterThan(0);
  });

  it('an unrelated later event never completes a refresh whose own envelope is still missing', () => {
    seedSurface({ meta: { composedAt: new Date(Date.now() - 60_000).toISOString() } });
    const token = store.beginActivity(SURFACE, 'refresh', 'refresh');
    expect(store.holdForModel(SURFACE, token, 12)).toBe(true);

    // Delivery is not ordered across processes: an envelope from another
    // process reaches the local hub before older ones are polled. Seq 13
    // for the same surface says nothing about seq 12.
    store.apply(13, {
      version: 'v1.0',
      updateDataModel: { surfaceId: SURFACE, path: '/meta/actionError', value: 'unrelated' },
    } as never);
    expect(store.activity[SURFACE]?.holdFor).toBe('model');
    expect(store.doneAt[SURFACE]).toBeUndefined();

    // The refresh's own last envelope, polled late, is the arrival.
    restamp(12);
    expect(store.activity[SURFACE]).toBeUndefined();
    expect(store.doneAt[SURFACE]).toBeGreaterThan(0);
  });

  it('a response naming no seq holds and never claims success — no envelope can be its arrival', () => {
    seedSurface({ meta: { composedAt: new Date(Date.now() - 60_000).toISOString() } });
    const token = store.beginActivity(SURFACE, 'refresh', 'refresh');
    expect(store.holdForModel(SURFACE, token, undefined)).toBe(true);
    restamp(1);
    restamp(2);
    // Still held: only a mounted footer's HOLD_WAIT_MS timeout ends it,
    // and that ends it as a failure — bounded busy, no flash.
    expect(store.activity[SURFACE]?.holdFor).toBe('model');
    expect(store.doneAt[SURFACE]).toBeUndefined();
  });

  it('a response landing mid-resync keeps the record held until the model is back', () => {
    const before = new Date(Date.now() - 60_000).toISOString();
    seedSurface({ meta: { composedAt: before } });
    const token = store.beginActivity(SURFACE, 'refresh', 'refresh');

    // control: resync clears the surfaces; the snapshot has not hydrated
    // yet when the HTTP response comes back. Nothing has ARRIVED — an
    // absent model is not an arrived one.
    store.resync();
    expect(store.surfaces[SURFACE]).toBeUndefined();
    expect(store.holdForModel(SURFACE, token, 3)).toBe(true);
    expect(store.activity[SURFACE]?.holdFor).toBe('model');
    expect(store.doneAt[SURFACE]).toBeUndefined();

    // The snapshot was taken before the refresh committed (watermark 2):
    // old data, still held and locked …
    store.apply(null, snapshot(before));
    store.setSurfaceUpto(SURFACE, 2);
    store.pruneAbsent(new Set([SURFACE]));
    expect(store.activity[SURFACE]?.holdFor).toBe('model');
    expect(store.doneAt[SURFACE]).toBeUndefined();

    // … until the replayed /meta envelope (seq 3) lands.
    restamp(3);
    expect(store.activity[SURFACE]).toBeUndefined();
    expect(store.doneAt[SURFACE]).toBeGreaterThan(0);
  });

  it('a forced resync keeps what is in flight: the rehydrated surface mounts locked and the response still completes it', async () => {
    let finish!: (v: { ok: boolean; message: string; value?: unknown }) => void;
    vi.spyOn(transport, 'callAgentFunction').mockImplementation(
      () => new Promise((resolve) => (finish = resolve)),
    );
    seedSurface({ meta: { composedAt: new Date(Date.now() - 60_000).toISOString() } });
    const footer = { id: 'footer', component: 'AppFooter', refineOptions: [], showRefresh: true };
    const first = render(AppFooterView, { props: { surfaceId: SURFACE, comp: footer } });
    await fireEvent.click(first.getByText('refresh'));
    await tick();
    const token = store.activity[SURFACE]?.token;

    // control: resync — the transport starts the surfaces over from the
    // index and its snapshots; the unchanged surface comes back.
    cleanup();
    store.resync();
    expect(store.surfaces[SURFACE]).toBeUndefined();
    store.apply(null, {
      version: 'v1.0',
      createSurface: {
        surfaceId: SURFACE,
        catalogId: 'nous-core',
        components: [],
        dataModel: { meta: { composedAt: new Date(Date.now() - 60_000).toISOString() } },
        metadata: { extensions: { com_nous_nonce: 'test-nonce' } },
      },
    } as never);
    store.pruneAbsent(new Set([SURFACE]));
    expect(store.activity[SURFACE]?.token).toBe(token);

    const second = render(AppFooterView, { props: { surfaceId: SURFACE, comp: footer } });
    expect((second.getByText('Refreshing') as HTMLButtonElement).disabled).toBe(true);

    finish(okSeq(1));
    await settle();
    restamp(1);
    await tick();
    expect(store.activity[SURFACE]).toBeUndefined();
    expect(store.doneAt[SURFACE]).toBeGreaterThan(0);
  });

  it('a successful action holds its activity until the server stamp arrives, then hands over', async () => {
    vi.spyOn(transport, 'postAction').mockResolvedValue({ ok: true, message: '' } as never);
    seedSurface({});
    const { getByText } = render(AppFooterView, {
      props: {
        surfaceId: SURFACE,
        comp: {
          id: 'footer',
          component: 'AppFooter',
          refineOptions: [],
          showRefresh: true,
          agentActions: [{ id: 'rebalance', label: 'Rebalance' }],
        },
      },
    });

    await fireEvent.click(getByText('Rebalance'));
    await settle();
    // The POST succeeded but no stamp has been delivered yet: the local
    // activity stays, the pressed control keeps its spinner, and every
    // control stays disabled — no gap for a second tap.
    expect(store.activity[SURFACE]).toMatchObject({ kind: 'act', id: 'rebalance' });
    const pressed = getByText('Rebalance') as HTMLButtonElement;
    expect(pressed.disabled).toBe(true);
    expect(pressed.querySelector('.spin')).not.toBeNull();
    expect((getByText('refresh') as HTMLButtonElement).disabled).toBe(true);

    // The SSE envelope lands: the stamp takes over and the local record ends.
    store.apply(null, {
      version: 'v1.0',
      updateDataModel: {
        surfaceId: SURFACE,
        path: '/meta/pendingAction',
        value: { id: 'rebalance', label: 'Rebalance', at: new Date().toISOString(), timeout_s: 300 },
      },
    } as never);
    await settle();
    expect(store.activity[SURFACE]).toBeUndefined();
    expect((getByText('Rebalance') as HTMLButtonElement).disabled).toBe(true);
    expect(getByText('Rebalance').querySelector('.spin')).not.toBeNull();
  });

  it('the hold is bounded: with no stamp in HOLD_WAIT_MS the controls release', async () => {
    vi.useFakeTimers();
    try {
      vi.spyOn(transport, 'postAction').mockResolvedValue({ ok: true, message: '' } as never);
      seedSurface({});
      const { getByText } = render(AppFooterView, {
        props: {
          surfaceId: SURFACE,
          comp: {
            id: 'footer',
            component: 'AppFooter',
            refineOptions: [],
            showRefresh: false,
            agentActions: [{ id: 'rebalance', label: 'Rebalance' }],
          },
        },
      });
      await fireEvent.click(getByText('Rebalance'));
      await vi.advanceTimersByTimeAsync(0);
      await tick();
      expect(store.activity[SURFACE]?.kind).toBe('act');

      await vi.advanceTimersByTimeAsync(HOLD_WAIT_MS + 1);
      await tick();
      expect(store.activity[SURFACE]).toBeUndefined();
      expect(store.doneAt[SURFACE]).toBeUndefined();
      expect((getByText('Rebalance') as HTMLButtonElement).disabled).toBe(false);
    } finally {
      vi.useRealTimers();
    }
  });

  it('a surface removed while no footer is mounted ends its record in the store, and the late response resurrects nothing', async () => {
    let finish!: (v: { ok: boolean; message: string }) => void;
    vi.spyOn(transport, 'postAction').mockImplementation(
      () => new Promise((resolve) => (finish = resolve)),
    );
    seedSurface({});
    const footer = { id: 'footer', component: 'AppFooter', refineOptions: [], showRefresh: true, agentActions: [{ id: 'a', label: 'Go' }] };
    const first = render(AppFooterView, { props: { surfaceId: SURFACE, comp: footer } });
    await fireEvent.click(first.getByText('Go'));
    await tick();
    // The user focuses another surface: no footer for this one is mounted …
    cleanup();
    expect(store.activity[SURFACE]?.kind).toBe('act');

    // … and the worker's replacement arrives before the slow POST response.
    store.apply(null, { version: 'v1.0', deleteSurface: { surfaceId: SURFACE } } as never);
    expect(store.activity[SURFACE]).toBeUndefined();
    store.apply(null, {
      version: 'v1.0',
      createSurface: {
        surfaceId: SURFACE,
        catalogId: 'nous-core',
        components: [],
        dataModel: { meta: { composedAt: new Date().toISOString() } },
        metadata: { extensions: { com_nous_nonce: 'rotated-nonce' } },
      },
    } as never);

    finish({ ok: true, message: '' });
    await settle();
    expect(store.activity[SURFACE]).toBeUndefined();

    // Coming back finds the app unlocked.
    const back = render(AppFooterView, { props: { surfaceId: SURFACE, comp: footer } });
    expect((back.getByText('Go') as HTMLButtonElement).disabled).toBe(false);
    expect((back.getByText('refresh') as HTMLButtonElement).disabled).toBe(false);
  });

  it('a reconnect that prunes the surface ends its record too', () => {
    seedSurface({});
    store.beginActivity(SURFACE, 'refresh', 'refresh');
    store.pruneAbsent(new Set());
    expect(store.surfaces[SURFACE]).toBeUndefined();
    expect(store.activity[SURFACE]).toBeUndefined();
  });

  it('two stamps in the same server second are told apart by subtask_id, so a came-and-went retap releases at once', async () => {
    const at = new Date().toISOString();
    let finish!: (v: { ok: boolean; message: string }) => void;
    vi.spyOn(transport, 'postAction').mockImplementation(
      () => new Promise((resolve) => (finish = resolve)),
    );
    // A previous action's stamp was seen and cleared (it finished).
    seedSurface({ meta: { pendingAction: { id: 'a', label: 'Go', at, timeout_s: 300, subtask_id: 'sub-1' } } });
    store.apply(null, { version: 'v1.0', updateDataModel: { surfaceId: SURFACE, path: '/meta/pendingAction', value: null } } as never);
    const { getByText } = render(AppFooterView, {
      props: { surfaceId: SURFACE, comp: { id: 'footer', component: 'AppFooter', refineOptions: [], showRefresh: false, agentActions: [{ id: 'a', label: 'Go' }] } },
    });

    // Retap within the same second: the new stamp shares `at` but not identity.
    await fireEvent.click(getByText('Go'));
    await tick();
    store.apply(null, { version: 'v1.0', updateDataModel: { surfaceId: SURFACE, path: '/meta/pendingAction', value: { id: 'a', label: 'Go', at, timeout_s: 300, subtask_id: 'sub-2' } } } as never);
    store.apply(null, { version: 'v1.0', updateDataModel: { surfaceId: SURFACE, path: '/meta/pendingAction', value: null } } as never);
    await tick();

    finish({ ok: true, message: '' });
    await settle();
    expect(store.activity[SURFACE]).toBeUndefined();
    expect((getByText('Go') as HTMLButtonElement).disabled).toBe(false);
  });

  it('a footer destroyed mid-hold because its surface was removed releases the record', async () => {
    vi.spyOn(transport, 'postAction').mockResolvedValue({ ok: true, message: '' } as never);
    seedSurface({});
    const { getByText } = render(AppFooterView, {
      props: {
        surfaceId: SURFACE,
        comp: { id: 'footer', component: 'AppFooter', refineOptions: [], agentActions: [{ id: 'a', label: 'Go' }] },
      },
    });
    await fireEvent.click(getByText('Go'));
    await settle();
    expect(store.activity[SURFACE]?.holdSince).toBeGreaterThan(0);
    store.apply(null, { version: 'v1.0', deleteSurface: { surfaceId: SURFACE } } as never);
    expect(store.activity[SURFACE]).toBeUndefined();
    cleanup();
    expect(store.activity[SURFACE]).toBeUndefined();
  });

  it('a route remount keeps the record: the new footer stays locked and the original response completes it', async () => {
    let finish!: (v: { ok: boolean; message: string; value?: unknown }) => void;
    vi.spyOn(transport, 'callAgentFunction').mockImplementation(
      () => new Promise((resolve) => (finish = resolve)),
    );
    seedSurface({});
    const footer = { id: 'footer', component: 'AppFooter', refineOptions: [], showRefresh: true };
    const first = render(AppFooterView, { props: { surfaceId: SURFACE, comp: footer } });
    await fireEvent.click(first.getByText('refresh'));
    await tick();
    const token = store.activity[SURFACE]?.token;
    expect(store.activity[SURFACE]?.kind).toBe('refresh');

    // Feed → focused view: the surface is unchanged, only the footer is
    // destroyed and mounted again.
    cleanup();
    expect(store.activity[SURFACE]?.token).toBe(token);
    const second = render(AppFooterView, { props: { surfaceId: SURFACE, comp: footer } });
    const pressed = second.getByText('Refreshing') as HTMLButtonElement;
    expect(pressed.disabled).toBe(true);
    expect(pressed.querySelector('.spin')).not.toBeNull();
    expect((second.getByText('close') as HTMLButtonElement).disabled).toBe(true);

    finish(okSeq(1));
    await settle();
    restamp(1);
    await tick();
    expect(store.activity[SURFACE]).toBeUndefined();
    expect(store.doneAt[SURFACE]).toBeGreaterThan(0);
    expect((second.getByText('refresh') as HTMLButtonElement).disabled).toBe(false);
  });

  it('an action handed off after a route remount is held by the new footer until the stamp', async () => {
    let finish!: (v: { ok: boolean; message: string }) => void;
    vi.spyOn(transport, 'postAction').mockImplementation(
      () => new Promise((resolve) => (finish = resolve)),
    );
    seedSurface({});
    const footer = {
      id: 'footer',
      component: 'AppFooter',
      refineOptions: [],
      showRefresh: false,
      agentActions: [{ id: 'a', label: 'Go' }],
    };
    const first = render(AppFooterView, { props: { surfaceId: SURFACE, comp: footer } });
    await fireEvent.click(first.getByText('Go'));
    await tick();
    cleanup();
    const second = render(AppFooterView, { props: { surfaceId: SURFACE, comp: footer } });
    finish({ ok: true, message: '' });
    await settle();
    expect(store.activity[SURFACE]?.holdSince).toBeGreaterThan(0);
    expect((second.getByText('Go') as HTMLButtonElement).disabled).toBe(true);

    store.apply(null, {
      version: 'v1.0',
      updateDataModel: {
        surfaceId: SURFACE,
        path: '/meta/pendingAction',
        value: { id: 'a', label: 'Go', at: new Date().toISOString(), timeout_s: 300 },
      },
    } as never);
    await settle();
    expect(store.activity[SURFACE]).toBeUndefined();
    // Still locked — by the fresh stamp now, not the record.
    expect((second.getByText('Go') as HTMLButtonElement).disabled).toBe(true);
  });

  it('a success response that lands after the stamp already came and went releases at once', async () => {
    let finish!: (v: { ok: boolean; message: string }) => void;
    vi.spyOn(transport, 'postAction').mockImplementation(
      () => new Promise((resolve) => (finish = resolve)),
    );
    seedSurface({});
    const { getByText, container } = render(AppFooterView, {
      props: {
        surfaceId: SURFACE,
        comp: {
          id: 'footer',
          component: 'AppFooter',
          refineOptions: [],
          showRefresh: true,
          agentActions: [{ id: 'a', label: 'Go' }],
        },
      },
    });
    await fireEvent.click(getByText('Go'));
    await tick();
    // Meanwhile over SSE: the stamp, then the watcher's failure — stamp
    // cleared, actionError written.
    const stamp = { id: 'a', label: 'Go', at: new Date().toISOString(), timeout_s: 300 };
    store.apply(null, { version: 'v1.0', updateDataModel: { surfaceId: SURFACE, path: '/meta/pendingAction', value: stamp } } as never);
    store.apply(null, { version: 'v1.0', updateDataModel: { surfaceId: SURFACE, path: '/meta/pendingAction', value: null } } as never);
    store.apply(null, { version: 'v1.0', updateDataModel: { surfaceId: SURFACE, path: '/meta/actionError', value: 'Go: the action failed' } } as never);
    await tick();

    finish({ ok: true, message: '' });
    await settle();
    expect(store.activity[SURFACE]).toBeUndefined();
    expect(store.doneAt[SURFACE]).toBeUndefined();
    expect((getByText('Go') as HTMLButtonElement).disabled).toBe(false);
    expect((getByText('refresh') as HTMLButtonElement).disabled).toBe(false);
    expect(container.textContent).not.toContain('Go: the action failed');
    expect(render(CardWork, { props: { surfaceId: SURFACE } }).container.textContent).toContain('Go: the action failed');
  });

  it('a footer destroyed while its POST is in flight releases its record; the late response resurrects nothing and clobbers no successor', async () => {
    let finish!: (v: { ok: boolean; message: string }) => void;
    vi.spyOn(transport, 'postAction').mockImplementation(
      () => new Promise((resolve) => (finish = resolve)),
    );
    seedSurface({});
    const first = render(AppFooterView, {
      props: {
        surfaceId: SURFACE,
        comp: { id: 'footer', component: 'AppFooter', refineOptions: [], agentActions: [{ id: 'a', label: 'Go' }] },
      },
    });
    await fireEvent.click(first.getByText('Go'));
    await tick();
    expect(store.activity[SURFACE]?.kind).toBe('act');

    // The whole action finished before the response arrived: the surface
    // was replaced (deleteSurface destroys this footer; createSurface
    // brings the successor).
    store.apply(null, { version: 'v1.0', deleteSurface: { surfaceId: SURFACE } } as never);
    cleanup();
    expect(store.activity[SURFACE]).toBeUndefined();
    store.apply(null, {
      version: 'v1.0',
      createSurface: {
        surfaceId: SURFACE,
        catalogId: 'nous-core',
        components: [],
        dataModel: { meta: { composedAt: new Date().toISOString() } },
        metadata: { extensions: { com_nous_nonce: 'rotated-nonce' } },
      },
    } as never);
    vi.spyOn(performance, 'now').mockReturnValue(performance.now() + 1000); // the cards have been there for a while

    // The replacement footer begins its own record …
    let finishRefresh!: (v: { ok: boolean; message: string; value?: unknown }) => void;
    vi.spyOn(transport, 'callAgentFunction').mockImplementation(
      () => new Promise((resolve) => (finishRefresh = resolve)),
    );
    const second = render(AppFooterView, {
      props: { surfaceId: SURFACE, comp: { id: 'footer', component: 'AppFooter', refineOptions: [], showRefresh: true } },
    });
    await fireEvent.click(second.getByText('refresh'));
    await tick();
    expect(store.activity[SURFACE]?.kind).toBe('refresh');

    // … and the dead footer's response, when it finally lands, touches nothing.
    finish({ ok: true, message: '' });
    await settle();
    expect(store.activity[SURFACE]?.kind).toBe('refresh');
    expect(store.doneAt[SURFACE]).toBeUndefined();

    finishRefresh(okSeq(1));
    await settle();
    restamp(1);
    await tick();
    expect(store.activity[SURFACE]).toBeUndefined();
    expect(store.doneAt[SURFACE]).toBeGreaterThan(0);
  });

  it('a call that returns after the footer was pointed at another card ends its own card\'s record, not the new card\'s', async () => {
    const OTHER = 'microapp-other-surface';
    for (const press of ['Go', 'refresh']) {
      seedSurface({});
      store.apply(null, {
        version: 'v1.0',
        createSurface: { surfaceId: OTHER, catalogId: 'nous-core', components: [], dataModel: {}, metadata: { extensions: { com_nous_nonce: 'n2' } } },
      } as never);
      vi.spyOn(performance, 'now').mockReturnValue(performance.now() + 1000); // the cards have been there for a while
      let finish!: (v: { ok: boolean; message: string }) => void;
      const hang = () => new Promise((resolve) => (finish = resolve as never));
      vi.spyOn(transport, 'postAction').mockImplementation(hang as never);
      vi.spyOn(transport, 'callAgentFunction').mockImplementation(hang as never);
      const comp = { id: 'footer', component: 'AppFooter', refineOptions: [], showRefresh: true, agentActions: [{ id: 'a', label: 'Go' }] };
      const view = render(AppFooterView, { props: { surfaceId: SURFACE, comp } });
      await fireEvent.click(view.getByText(press));
      await tick();
      expect(store.activity[SURFACE]).toBeDefined();

      // The person opens another card: the same footer now names OTHER.
      await view.rerender({ surfaceId: OTHER, comp });
      finish({ ok: false, message: 'nope' });
      await settle();
      expect(store.activity[SURFACE]).toBeUndefined();
      view.unmount();
      vi.restoreAllMocks();
    }
  });

  it('the pressed control is identified by id, so two same-label controls never both spin', async () => {
    vi.spyOn(transport, 'postAction').mockResolvedValue({ ok: true, message: '' } as never);
    let finish!: (v: { ok: boolean; message: string; value?: unknown }) => void;
    vi.spyOn(transport, 'callAgentFunction').mockImplementation(
      () => new Promise((resolve) => (finish = resolve)),
    );
    seedSurface({});
    const { getAllByText } = render(AppFooterView, {
      props: {
        surfaceId: SURFACE,
        comp: {
          id: 'footer',
          component: 'AppFooter',
          showRefresh: false,
          refineOptions: [
            { id: 'week', label: 'Focus' },
            { id: 'month', label: 'Focus' },
          ],
          agentActions: [
            { id: 'sync-a', label: 'Sync' },
            { id: 'sync-b', label: 'Sync' },
          ],
        },
      },
    });

    const [syncA, syncB] = getAllByText('Sync') as HTMLButtonElement[];
    await fireEvent.click(syncB);
    await settle();
    expect(store.activity[SURFACE]).toMatchObject({ kind: 'act', id: 'sync-b' });
    expect(syncB.classList.contains('pressed')).toBe(true);
    expect(syncB.querySelector('.spin')).not.toBeNull();
    expect(syncA.classList.contains('pressed')).toBe(false);
    expect(syncA.querySelector('.spin')).toBeNull();

    // Release the hold, then a refine with a shared label.
    store.endActivity(SURFACE, false);
    await tick();
    cleanup();
    seedSurface({});
    const again = render(AppFooterView, {
      props: {
        surfaceId: SURFACE,
        comp: {
          id: 'footer',
          component: 'AppFooter',
          showRefresh: false,
          refineOptions: [
            { id: 'week', label: 'Focus' },
            { id: 'month', label: 'Focus' },
          ],
        },
      },
    });
    const [week, month] = again.getAllByText('Focus') as HTMLButtonElement[];
    await fireEvent.click(month);
    await tick();
    expect(store.activity[SURFACE]).toMatchObject({ kind: 'refine', id: 'month' });
    expect(month.classList.contains('pressed')).toBe(true);
    expect(week.classList.contains('pressed')).toBe(false);
    expect(week.querySelector('.spin')).toBeNull();
    finish(okSeq(1));
    await settle();
  });

  it('sections dim while the app is working and recover afterwards', async () => {
    seedSurface({}, [
      { id: 'sec', component: 'Section', title: 'S', child: 'txt' },
      { id: 'txt', component: 'Text', text: 'hello' },
    ]);
    const { container } = render(SectionView, {
      props: { surfaceId: SURFACE, comp: { id: 'sec', component: 'Section', title: 'S', child: 'txt' } },
    });
    const section = container.querySelector('.app-section')!;
    expect(section.classList.contains('dim')).toBe(false);

    store.beginActivity(SURFACE, 'refresh', 'refresh');
    await tick();
    expect(section.classList.contains('dim')).toBe(true);

    store.endActivity(SURFACE, true);
    await tick();
    expect(section.classList.contains('dim')).toBe(false);
  });
});

describe('AppHeaderView age after the page was hidden', () => {
  it('refreshes the age as soon as the page is visible again, not at the next 30s tick', async () => {
    const t0 = Date.now();
    const now = vi.spyOn(Date, 'now').mockReturnValue(t0);
    seedSurface({ meta: { composedAt: new Date(t0 - 5 * 60_000).toISOString() } });
    const { container } = render(AppHeaderView, {
      props: {
        surfaceId: SURFACE,
        comp: { id: 'header', component: 'AppHeader', title: 'T', composedAt: { path: '/meta/composedAt' } },
      },
    });
    expect(container.querySelector('.stamp')!.textContent).toContain('5m ago');

    // The phone slept for two hours; the timer did not run.
    now.mockReturnValue(t0 + 2 * 3600_000);
    document.dispatchEvent(new Event('visibilitychange'));
    await tick();
    expect(container.querySelector('.stamp')!.textContent).toContain('2h ago');
  });
});
