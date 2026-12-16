import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { render, screen, fireEvent, waitFor, cleanup, within } from '@testing-library/svelte';
import GoalReview from './GoalReview.svelte';
import { type GoalReview as Review, type ReviewCycle } from '../../lib/goals';

// The review block of a team's goal (GET /goals/{ref} `review`) over a stubbed POST /goals/{ref}/review/restart. The
// shapes are those of nous/goals/review_contract.py and tests/review_contract_fixtures.py; every value is made up.

const HELD: ReviewCycle = {
  n: 1, version: 3, phase: 'held', generation: 2, round: 2, sched_date: null, held_reason: 'two_failed_reviews', hold_reason: 'round 2 did not pass',
  findings: ['F1: the report cites a file that is not in the candidate'], findings_total: 1,
  checks: [
    { id: 'c1', result: 'pass', refs: ['obs-call_1'] },
    { id: 'c2', result: 'fail', refs: ['obs-call_2'] },
    { id: 'c3', result: 'not_run', refs: [] },
  ],
  checks_total: 3, can_restart: true,
};
const OPEN: ReviewCycle = { ...HELD, phase: 'building', generation: 0, round: 0, held_reason: null, hold_reason: null, findings: [], findings_total: 0, checks: [], checks_total: 0, can_restart: false };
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
    [{ ...OPEN, phase: 'findings', generation: 1, round: 1, findings: ['F1'], findings_total: 1 }, 'Fixes needed (round 1 of 2)'],
    [{ ...OPEN, phase: 'passed', generation: 2, round: 1 }, 'Review passed'],
    [HELD, 'Held: needs you'],
  ] as [ReviewCycle, string][])('says the phase in plain words: %#', (cycle, words) => {
    show(cycle);
    expect(screen.getByText(words).className).toContain('status-pill');
    expect(screen.getByText('The goal is marked done only after a reviewer that did not do the work passes it.')).toBeTruthy();
  });

  it.each([
    ['two_failed_reviews', 'Failed review twice'],
    ['unresolved', 'Reviewer and critic could not agree'],
    ['reviewer_unavailable', 'The reviewer could not run'],
    ['no_capacity', 'Not enough budget left to review'],
  ] as const)('says why it is held in words: %s', (reason, words) => {
    show({ ...HELD, held_reason: reason });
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
    expect(screen.getByText('Cycle 1.')).toBeTruthy();
    expect(screen.getByText('Why it is held: round 2 did not pass')).toBeTruthy();
    expect(screen.getByText(HELD.findings[0])).toBeTruthy();
    const checks = screen.getByText('c2').closest('ul') as HTMLElement;
    expect([...checks.querySelectorAll('li')].map((li) => li.textContent?.replace(/\s+/g, ' ').trim())).toEqual([
      'c1 Passed Evidence: obs-call_1', 'c2 Failed Evidence: obs-call_2', 'c3 Not run',
    ]);
  });

  it('names a daily goal\'s day', () => {
    show({ ...OPEN, sched_date: '2026-12-16' });
    expect(screen.getByText('Cycle 1 for 2026-12-16.')).toBeTruthy();
  });

  it('shows the reviewer\'s text as text, never as markup, and says how many are shown', () => {
    const hostile = '<img src=x onerror="alert(1)"><b>bold</b>';
    show({ ...HELD, findings: [hostile], findings_total: 30 });
    expect(screen.getByText(hostile)).toBeTruthy();
    expect(document.querySelector('img')).toBeNull();
    expect(screen.getByText('Showing 1 of 30.')).toBeTruthy();
  });

  it('says when review is switched off', () => {
    show(OPEN, { enabled: false });
    expect(screen.getByText(/Review is off .*marked done without a review/)).toBeTruthy();
  });

  it('offers Restart fixing only when it can restart', () => {
    show({ ...HELD, can_restart: false });
    expect(screen.queryByRole('button', { name: 'Restart fixing' })).toBeNull();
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

  it('a stale click says the server\'s sentence and reads the goal again', async () => {
    reply = [409, { error: 'the cycle has moved on', code: 'stale' }];
    const { container } = show();
    await fireEvent.click(screen.getByRole('button', { name: 'Restart fixing' }));
    await fireEvent.click(screen.getByRole('button', { name: 'Yes, restart' }));
    expect((await within(container).findByRole('alert')).textContent).toBe('The cycle has moved on.');
    expect(onChanged).toHaveBeenCalledTimes(1);
  });
});
