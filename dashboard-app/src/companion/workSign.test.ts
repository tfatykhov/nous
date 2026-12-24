import { readFileSync } from 'node:fs';
import { join } from 'node:path';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, render } from '@testing-library/svelte';
import { tick } from 'svelte';
import Steps from './Steps.svelte';
import WorkSign, { pictureOf } from './WorkSign.svelte';
import type { Message } from './talk.svelte';

// The sign beside "Nous is working": which picture stands there, how long it stays, and when it moves.

const sign = (root: ParentNode) => root.querySelector('svg')!;
const picture = (root: ParentNode) => sign(root).getAttribute('data-picture');

beforeEach(() => void vi.useFakeTimers());
afterEach(() => {
  cleanup();
  vi.useRealTimers();
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

describe('the picture', () => {
  it.each([
    ['search', 'search'], ['memory', 'search'],
    ['page', 'read'], ['browser', 'read'], ['file', 'read'],
    ['command', 'run'], ['chart', 'chart'], ['card', 'write'],
    ['think', 'nous'], ['helper', 'nous'], ['send', 'nous'], ['service', 'nous'], ['other', 'nous'],
    ['a kind of tomorrow', 'nous'], ['constructor', 'nous'], [undefined, 'nous'],
  ])('for %s is %s', (kind, expected) => {
    expect(pictureOf(kind)).toBe(expected);
    const { container } = render(WorkSign, { kind });
    expect(picture(container)).toBe(expected);
    expect(container.querySelectorAll('g.on')).toHaveLength(1);
    expect(sign(container).getAttribute('aria-hidden')).toBe('true');
  });

  it('is the lines filling in while the reply is written', () => {
    expect(pictureOf(undefined, true)).toBe('write');
  });

  it('stands at least 600 ms, and only the newest step follows it', async () => {
    const { container, rerender } = render(WorkSign, { kind: 'think' });
    await vi.advanceTimersByTimeAsync(5000);
    await rerender({ kind: 'search' });
    await vi.advanceTimersByTimeAsync(1);
    expect(picture(container)).toBe('search'); // the N stood long enough
    await vi.advanceTimersByTimeAsync(200);
    await rerender({ kind: 'command' });
    await vi.advanceTimersByTimeAsync(200);
    await rerender({ kind: 'chart' });
    await vi.advanceTimersByTimeAsync(190);
    expect(picture(container)).toBe('search');
    await vi.advanceTimersByTimeAsync(20);
    expect(picture(container)).toBe('chart');
  });

  it('stays when the work comes back to it in that time', async () => {
    const { container, rerender } = render(WorkSign, { kind: 'search' });
    await rerender({ kind: 'think' });
    await vi.advanceTimersByTimeAsync(300);
    await rerender({ kind: 'memory' });
    await vi.advanceTimersByTimeAsync(2000);
    expect(picture(container)).toBe('search');
  });
});

describe('the motion', () => {
  it('rests while the sign is out of view or the page is hidden', async () => {
    let report: (entries: { isIntersecting: boolean }[]) => void = () => {};
    const disconnect = vi.fn();
    vi.stubGlobal('IntersectionObserver', class {
      constructor(callback: typeof report) { report = callback; }
      observe() {}
      disconnect = disconnect;
    });
    const { container, unmount } = render(WorkSign, { kind: 'search' });
    const moves = () => sign(container).classList.contains('live');
    await tick();
    expect(moves()).toBe(true);
    report([{ isIntersecting: false }]);
    await tick();
    expect(moves()).toBe(false);
    report([{ isIntersecting: true }]);
    await tick();
    expect(moves()).toBe(true);
    const state = vi.spyOn(document, 'visibilityState', 'get').mockReturnValue('hidden');
    document.dispatchEvent(new Event('visibilitychange'));
    await tick();
    expect(moves()).toBe(false);
    state.mockReturnValue('visible');
    document.dispatchEvent(new Event('visibilitychange'));
    await tick();
    expect(moves()).toBe(true);
    unmount();
    expect(disconnect).toHaveBeenCalled();
  });

  it('is declared only for readers who did not ask for less, on properties that need no layout', () => {
    const css = readFileSync(join(__dirname, 'WorkSign.svelte'), 'utf8').split('<style>')[1];
    const start = css.indexOf('@media (prefers-reduced-motion: no-preference)');
    const end = css.indexOf('@keyframes');
    expect(start).toBeGreaterThan(0);
    expect(css.slice(0, start) + css.slice(end)).not.toMatch(/animation|transition|stroke-dasharray/);
    const moved = [...css.slice(end).matchAll(/\{ ([\w-]+):/g)].map((m) => m[1]);
    expect(new Set(moved)).toEqual(new Set(['transform', 'opacity', 'stroke-dashoffset']));
  });
});

describe('the sign beside the steps', () => {
  type Items = NonNullable<Message['steps']>['items'];
  const step = (kind: string, state = 'done'): Items[number] => ({ kind, label: 'A step', detail: null, state, seconds: 3, count: 1 }) as Items[number];
  const show = (items: Items | null, over = {}) =>
    render(Steps, { steps: items && { seconds: 9, items }, live: true, word: 'Thinking', writing: false, ...over });

  it('is the same one from the first word to the steps, and follows the running step', async () => {
    const { container, rerender } = show(null);
    const first = sign(container);
    expect(picture(container)).toBe('nous');
    expect(container.textContent!.trim()).toBe('Thinking');
    await rerender({ steps: { seconds: 9, items: [step('search'), step('command', 'running')] } });
    await vi.advanceTimersByTimeAsync(700);
    expect(sign(container)).toBe(first);
    expect(picture(container)).toBe('run');
    expect(container.textContent).toContain('A step');
    await rerender({ steps: { seconds: 9, items: [step('search'), step('command')] } });
    await vi.advanceTimersByTimeAsync(700);
    expect(picture(container)).toBe('nous'); // between two steps
    expect(container.textContent).toContain('Nous is working');
    await rerender({ writing: true });
    await vi.advanceTimersByTimeAsync(700);
    expect(picture(container)).toBe('write');
  });

  it('becomes the still N itself when the reply ends, at once', async () => {
    const { container, rerender } = show(null, { writing: true });
    const first = sign(container);
    await vi.advanceTimersByTimeAsync(100);
    await rerender({ live: false, writing: false });
    await vi.advanceTimersByTimeAsync(1);
    expect(sign(container)).toBe(first);
    expect(picture(container)).toBe('nous');
    expect(first.classList.contains('still')).toBe(true);
    expect(container.querySelector('ol, button')).toBeNull(); // no steps, so nothing to show
  });

  it.each(['done', 'stopped', 'failed'])('is the still N before the summary when the last step is %s', (state) => {
    const { container } = show([step('search', state)], { live: false });
    expect(container.querySelectorAll('svg')).toHaveLength(1);
    expect(picture(container)).toBe('nous');
    expect([...sign(container).classList].filter((c) => !c.startsWith('svelte-'))).toEqual(['still']);
    expect(container.querySelector('.sway, .lens, .down, .caret, .w1, .bar')).toBeNull(); // the ribbon hangs straight
    expect(sign(container).nextElementSibling!.textContent).toMatch(/^1 step, 9 sec\./);
  });
});
