import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { render, screen, fireEvent, waitFor, cleanup, within } from '@testing-library/svelte';
import GoalReview from './GoalReview.svelte';
import { type GoalReview as Review, type ReviewCycle } from '../../lib/goals';

// The review block of a team's goal (GET /goals/{ref} `review`) over a stubbed POST /goals/{ref}/review/restart. The
// shapes are those of nous/goals/review_contract.py and tests/review_contract_fixtures.py; every value is made up.

const HELD: ReviewCycle = {
  n: 1, version: 3, phase: 'held', generation: 2, round: 2, sched_date: null, held_reason: 'two_failed_reviews',
  findings: ['F1: the report cites a file that is not in the candidate'], findings_total: 1,
  checks: [
    { id: 'c1', result: 'pass', refs: ['obs-call_1'] },
    { id: 'c2', result: 'fail', refs: ['obs-call_2'] },
    { id: 'c3', result: 'not_run', refs: [] },
  ],
  checks_total: 3, can_restart: true,
};
const OPEN: ReviewCycle = { ...HELD, phase: 'building', generation: 0, round: 0, held_reason: null, findings: [], findings_total: 0, checks: [], checks_total: 0, can_restart: false };
const view = (cycle: ReviewCycle = HELD, over: Partial<Review> = {}): Review => ({ enabled: true, model: 'auto', cycle, ...over });
const show = (cycle: ReviewCycle = HELD, over: Partial<Review> = {}) =>
  render(GoalReview, { ref: 'G-0007', review: view(cycle, over), cycle, onChanged });

let calls: { url: string; method: string; body: unknown }[] = [];
let reply: [number, unknown] = [200, { n: 2 }];
const onChanged = vi.fn(async () => {});

beforeEach(() => {
  calls = [];
  reply = [200, { n: 2 }];
  onChanged.mockClear();
  vi.stubGlobal('fetch', vi.fn(async (url: string, init: RequestInit = {}) => {
    calls.push({ url, method: init.method ?? 'GET', body: typeof init.body === 'string' ? JSON.parse(init.body) : undefined });
    return new Response(JSON.stringify(reply[1]), { status: reply[0] });
  }));
});
afterEach(() => { cleanup(); vi.unstubAllGlobals(); });

describe('GoalReview', () => {
  it.each([
    [{ ...OPEN, phase: 'building' }, 'Work in progress'],
    [{ ...OPEN, phase: 'ready', generation: 1 }, 'Waiting for review'],
    [{ ...OPEN, phase: 'reviewing', generation: 1 }, 'Being reviewed'],
    [{ ...OPEN, phase: 'findings', generation: 1, round: 1, findings: ['F1'], findings_total: 1 }, 'Fixes needed'],
    [{ ...OPEN, phase: 'passed', generation: 2, round: 1 }, 'Review passed'],
    [HELD, 'Held: needs you'],
  ] as [ReviewCycle, string][])('says the phase in plain words: %#', (cycle, words) => {
    show(cycle);
    expect(screen.getByText(words).className).toContain('status-pill');
    expect(screen.getByText(/^Review is on: before the lead delivers/)).toBeTruthy();
    expect(screen.queryByText(/^Review is off/)).toBeNull();
  });

  it.each([
    ['two_failed_reviews', 'Failed review twice'],
    ['unresolved', 'Reviewer and critic could not agree'],
    ['reviewer_unavailable', 'The reviewer could not run'],
    ['no_capacity', 'Not enough budget left to review'],
  ] as const)('says why it is held in words: %s', (reason, words) => {
    // Only two failed reviews hold at round 2; the other holds come at once, after 0 or 1 failures.
    const failed = { two_failed_reviews: 2, unresolved: 1, reviewer_unavailable: 0, no_capacity: 0 }[reason];
    show({ ...HELD, held_reason: reason, round: failed, generation: failed === 0 ? 1 : HELD.generation });
    expect(screen.getByText(words)).toBeTruthy();
  });

  it('says no held reason for a cycle that is not held, or for one it does not know', () => {
    show({ ...OPEN, phase: 'reviewing', held_reason: 'two_failed_reviews' });
    expect(screen.queryByText('Failed review twice')).toBeNull();
    cleanup();
    show({ ...HELD, held_reason: 'inconclusive' as never });
    expect(document.querySelector('.held')).toBeNull();
  });

  it('shows the held cycle: why, findings and each check with its evidence', () => {
    show();
    expect(screen.getByText('Cycle 1. Failed reviews: 2 of 2.')).toBeTruthy();
    expect(screen.getByText('Failed review twice')).toBeTruthy();
    expect(screen.getByText(HELD.findings[0])).toBeTruthy();
    const checks = screen.getByText('c2').closest('ul') as HTMLElement;
    expect([...checks.querySelectorAll('li')].map((li) => li.textContent?.replace(/\s+/g, ' ').trim())).toEqual([
      'c1 Passed Evidence: obs-call_1', 'c2 Failed Evidence: obs-call_2', 'c3 Not run',
    ]);
  });

  it('names a daily goal\'s day', () => {
    show({ ...OPEN, sched_date: '2026-12-16' });
    expect(screen.getByText('Cycle 1 for 2026-12-16. Failed reviews: 0 of 2.')).toBeTruthy();
  });

  it('shows the reviewer\'s text as text, never as markup, and says how many are shown', () => {
    const hostile = '<img src=x onerror="alert(1)"><b>bold</b>';
    show({ ...HELD, findings: [hostile], findings_total: 30 });
    expect(screen.getByText(hostile)).toBeTruthy();
    expect(document.querySelector('img')).toBeNull();
    expect(screen.getByText('Showing 1 of 30.')).toBeTruthy();
  });

  it('says only the policy in force: off, and that a goal already held stays held', () => {
    show(HELD, { enabled: false });
    expect(screen.getByText(/^Review is off .*does not release a goal that is already held\.$/)).toBeTruthy();
    expect(screen.queryByText(/^Review is on/)).toBeNull();
  });

  it('with review off, nothing on the card says the work is reviewed', () => {
    const { container } = show(HELD, { enabled: false });
    const card = container.textContent ?? '';
    expect(screen.getByText('Starts a new cycle and carries over any findings. The team can spend tokens again.')).toBeTruthy();
    expect(card).not.toMatch(/reviewed again|Review is on|before the lead delivers/);
  });

  it('keeps a separate pause clear before and after restarting', async () => {
    render(GoalReview, { ref: 'G-0007', review: view(HELD, {}), cycle: HELD, onChanged, staysPaused: true });
    expect(screen.getByText(/stays paused until you resume/)).toBeTruthy();
    await fireEvent.click(screen.getByRole('button', { name: 'Restart fixing' }));
    await fireEvent.click(screen.getByRole('button', { name: 'Yes, restart' }));
    expect((await screen.findByRole('status')).textContent).toBe('Cycle 2 started. The goal stays paused.');
  });

  it('promises no pass when it offers a restart', () => {
    show();
    const text = screen.getByText(/^Starts a new cycle/).textContent ?? '';
    expect(text).not.toMatch(/passes|two more/);
  });

  it('offers Restart fixing only when it can restart', () => {
    show({ ...HELD, can_restart: false });
    expect(screen.queryByRole('button', { name: 'Restart fixing' })).toBeNull();
  });

  it('confirms the exact total before resuming a review', async () => {
    show({ ...HELD, held_reason: 'no_capacity', required_total: 2190000 });
    await fireEvent.click(screen.getByRole('button', { name: `Raise total to ${(2190000).toLocaleString()}` }));
    expect(calls).toEqual([]);
    await fireEvent.click(screen.getByRole('button', { name: 'Yes, raise the total' }));
    await waitFor(() => expect(onChanged).toHaveBeenCalledTimes(1));
    expect(calls[0].body).toEqual({ n: 1, version: 3, required_total: 2190000 });
  });

  it('asks first, then sends the cycle and version shown, and reads the goal again', async () => {
    show();
    await fireEvent.click(screen.getByRole('button', { name: 'Restart fixing' }));
    expect(calls).toEqual([]);
    await fireEvent.click(screen.getByRole('button', { name: 'Yes, restart' }));
    await waitFor(() => expect(onChanged).toHaveBeenCalledTimes(1));
    expect(calls).toEqual([{ url: '/goals/G-0007/review/restart', method: 'POST', body: { n: 1, version: 3 } }]);
    expect((await screen.findByRole('status')).textContent).toBe('Cycle 2 started. The team works on the fixes.');
  });

  it('a new version shown between the two clicks withdraws the question; Yes then sends only the version confirmed', async () => {
    const { rerender } = show();
    await fireEvent.click(screen.getByRole('button', { name: 'Restart fixing' }));
    const v4 = { ...HELD, version: 4 };
    await rerender({ ref: 'G-0007', review: view(v4), cycle: v4, onChanged });
    expect(screen.queryByRole('button', { name: 'Yes, restart' })).toBeNull();
    expect(calls).toEqual([]);
    await fireEvent.click(screen.getByRole('button', { name: 'Restart fixing' }));
    await fireEvent.click(screen.getByRole('button', { name: 'Yes, restart' }));
    await waitFor(() => expect(calls).toEqual([{ url: '/goals/G-0007/review/restart', method: 'POST', body: { n: 1, version: 4 } }]));
  });

  it.each([
    ['another cycle', { n: 2 }, 'G-0007'],
    ['another goal', {}, 'G-0008'],
  ] as const)('the question is withdrawn for %s', async (_what, change, ref) => {
    const { rerender } = show();
    await fireEvent.click(screen.getByRole('button', { name: 'Restart fixing' }));
    const next = { ...HELD, ...change };
    await rerender({ ref, review: view(next), cycle: next, onChanged });
    expect(screen.queryByRole('button', { name: 'Yes, restart' })).toBeNull();
    expect(calls).toEqual([]);
  });

  it('a cycle that stops being restartable withdraws the question, and it does not come back when it can again', async () => {
    const { rerender } = show();
    await fireEvent.click(screen.getByRole('button', { name: 'Restart fixing' }));
    const off = { ...HELD, can_restart: false };
    await rerender({ ref: 'G-0007', review: view(off), cycle: off, onChanged });
    expect(screen.queryByRole('button')).toBeNull();
    await rerender({ ref: 'G-0007', review: view(HELD), cycle: HELD, onChanged });
    expect(screen.queryByRole('button', { name: 'Yes, restart' })).toBeNull();
    expect(screen.getByRole('button', { name: 'Restart fixing' })).toBeTruthy();
    expect(calls).toEqual([]);
  });

  it('a stale click says the server\'s sentence and reads the goal again', async () => {
    reply = [409, { error: 'the cycle has moved on', code: 'stale' }];
    const { container } = show();
    await fireEvent.click(screen.getByRole('button', { name: 'Restart fixing' }));
    await fireEvent.click(screen.getByRole('button', { name: 'Yes, restart' }));
    expect((await within(container).findByRole('alert')).textContent).toBe('The cycle has moved on.');
    expect(onChanged).toHaveBeenCalledTimes(1);
  });
});

it('shows passed P3 notes separately as plain text', () => {
  show({ ...OPEN, phase: 'passed', generation: 1, notes: ['P3 <b>Typo</b>'], notes_total: 1 });
  expect(screen.getByRole('heading', { name: 'Notes' })).toBeTruthy();
  expect(screen.getByText('P3 <b>Typo</b>')).toBeTruthy();
  expect(screen.queryByText('What the reviewer found')).toBeNull();
});
