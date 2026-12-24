import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render } from '@testing-library/svelte';
import { tick } from 'svelte';
import CardWork from './CardWork.svelte';
import { DONE_FLASH_MS, HOLD_WAIT_MS } from './activity';
import { store } from './store.svelte';

function seed(surfaceId: string, task?: string) {
  store.apply(null, { version: 'v1.0', createSurface: {
    surfaceId, catalogId: 'nous-core', components: [],
    dataModel: { meta: {
      composedAt: new Date(Date.now() - 90000).toISOString(),
      pendingAction: task ? { id: 'check', subtask_id: task, label: 'Check the forecast', at: new Date(Date.now() - 8000).toISOString(), timeout_s: 60 } : null,
    } },
  } } as never);
}

function work(surfaceId = 'a', row = false) {
  return render(CardWork, { props: { surfaceId, row } }).container;
}

const search = { kind: 'search', label: 'Searching the web' };
const page = { kind: 'page', label: 'Reading a web page' };

describe('work on a card', () => {
  beforeEach(() => {
    vi.useFakeTimers();
    store.reset();
  });
  afterEach(() => {
    cleanup();
    vi.useRealTimers();
  });

  it('keeps a step off the model and out of the completion cursor, even after a reload', async () => {
    seed('a', 'first');
    seed('b', 'second');
    const first = work();
    const row = work('a', true);
    const second = work('b');
    const meta = JSON.stringify(store.surfaces.a.dataModel.meta);
    const announcement = first.querySelector('[role=status]')!;
    expect(announcement.textContent).toBe('Check the forecast. Nous is working');
    expect(row.textContent).toBe('Nous is working');
    store.cardStep({ surfaceId: 'a', taskId: 'first', step: search });
    store.cardStep({ surfaceId: 'b', taskId: 'second', step: page });
    store.cardStep({ surfaceId: 'a', taskId: 'unrelated', step: page });
    await vi.advanceTimersByTimeAsync(2000);
    expect(first.textContent).toContain('Searching the web');
    expect(second.textContent).toContain('Reading a web page');
    expect(first.querySelector('.elapsed')?.textContent).toBe('10s');
    expect(announcement.textContent).toBe('Check the forecast. Nous is working');
    expect(JSON.stringify(store.surfaces.a.dataModel.meta)).toBe(meta);
    expect(store.lastSeq).toBe(0);
    expect(store.doneAt.a).toBeUndefined();
    store.cardStep({ surfaceId: 'a', taskId: 'first', step: null });
    await tick();
    expect(first.querySelector('.words span')?.textContent).toBe('Nous is working');
    store.resync();
    seed('b', 'second');
    await tick();
    expect(second.querySelector('.words span')?.textContent).toBe('Nous is working');
    expect(second.textContent).not.toContain('Reading a web page');
    await vi.advanceTimersByTimeAsync(60000);
    expect(second.querySelector('.failed')?.textContent).toContain('No update came');
    expect(second.querySelector('button')?.textContent).toBe('Close');
    await fireEvent.click(second.querySelector('button')!);
    expect(second.querySelector('.work-bar')).toBeNull();
  });

  it('does not bring back a previous success when a subsequent error is dismissed', async () => {
    seed('a');
    const view = work();
    const token = store.beginActivity('a', 'refresh', 'refresh');
    store.endActivityIf('a', token, true);
    await tick();
    expect(view.querySelector('.done')).toBeTruthy();
    store.apply(1, { version: 'v1.0', updateDataModel: {
      surfaceId: 'a', path: '/meta/actionError', value: 'The update failed.',
    } } as never);
    await tick();
    await fireEvent.click(view.querySelector('.failed button')!);
    expect(view.querySelector('.work-bar')).toBeNull();
  });

  it('counts a new request after a stale stamp and ends its success flash', async () => {
    seed('a', 'expired');
    const view = work();
    await vi.advanceTimersByTimeAsync(60000);
    expect(view.querySelector('.failed')?.textContent).toContain('No update came');
    const token = store.beginActivity('a', 'refresh', 'refresh');
    await tick();
    await vi.advanceTimersByTimeAsync(3000);
    expect(view.querySelector('.elapsed')?.textContent).toBe('3s');
    store.endActivityIf('a', token, true);
    await tick();
    expect(view.querySelector('.done')?.textContent).toContain('Refreshing, 3s');
    await vi.advanceTimersByTimeAsync(DONE_FLASH_MS);
    expect(view.querySelector('.work-bar')).toBeNull();
  });

  it('shows only a slow plain button and keeps its label and elapsed time', async () => {
    seed('a');
    const view = work();
    const token = store.beginActivity('a', 'send', 'go', 'Send reminder');
    await tick();
    await vi.advanceTimersByTimeAsync(999);
    expect(view.querySelector('.working')).toBeNull();
    await vi.advanceTimersByTimeAsync(1001);
    expect(view.querySelector('.working')?.textContent).toContain('Send reminder');
    store.endActivityIf('a', token, true);
    await tick();
    expect(view.querySelector('.done')?.textContent).toContain('Send reminder, 2s');
    expect(view.querySelector('[role=status]')?.textContent).toBe('Updated');
    await vi.advanceTimersByTimeAsync(DONE_FLASH_MS);
    expect(view.querySelector('.work-bar')).toBeNull();
  });

  it('a step cannot satisfy a model hold; a missing update persists until dismissal or a new call', async () => {
    seed('a');
    const view = work();
    const token = store.beginActivity('a', 'refine', 'compact');
    store.holdForModel('a', token, 9);
    store.cardStep({ surfaceId: 'a', taskId: '9', step: page });
    store.apply(10, { version: 'v1.0', updateDataModel: { surfaceId: 'a', path: '/other', value: 1 } } as never);
    await tick();
    expect(view.querySelector('.working')?.textContent).toContain('Rethinking the layout');
    await vi.advanceTimersByTimeAsync(HOLD_WAIT_MS + 5000);
    expect(view.querySelector('.failed')?.textContent).toContain('No update came');
    expect(view.querySelector('.failed')?.textContent).toContain('Rethinking the layout');
    expect(store.doneAt.a).toBeUndefined();
    const next = store.beginActivity('a', 'refresh', 'refresh');
    await tick();
    expect(view.querySelector('.failed')).toBeNull();
    store.endActivityIf('a', next, false, 'The forecast service is busy.');
    await vi.advanceTimersByTimeAsync(30000);
    expect(view.querySelector('.failed')?.textContent).toContain('The forecast service is busy.');
    await fireEvent.click(view.querySelector('button')!);
    expect(view.querySelector('.work-bar')).toBeNull();
  });
});
