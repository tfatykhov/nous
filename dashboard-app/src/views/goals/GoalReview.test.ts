import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { render, screen, fireEvent, waitFor, cleanup, within } from '@testing-library/svelte';
import GoalReview from './GoalReview.svelte';
import { REVIEW_MODE_TEXT, type GoalReview as Review, type ReviewCycle, type UncertainSend } from '../../lib/goals';

// The review block of a team's goal (GET /goals/{ref} `review`) over a stubbed POST /goals/{ref}/review/restart. The
// shapes are those of nous/goals/review_contract.py and tests/review_contract_fixtures.py; every value is made up.

const HELD: ReviewCycle = {
  n: 1, version: 3, state: 'held', sched_date: null, round: 2, hold_reason: 'round 2 did not pass',
  findings: ['F1: the report cites a file that is not in the candidate'], findings_total: 1,
  checks: [
    { id: 'c1', result: 'pass', refs: ['obs-call_1'] },
    { id: 'c2', result: 'fail', refs: ['obs-call_2'] },
    { id: 'c3', result: 'not_run', refs: [] },
  ],
  checks_total: 3, can_restart: true,
};
const view = (over: Partial<Review> = {}): Review => ({ mode: 'ready', pending_restart: false, enabled: true, model: 'auto', cycle: HELD, uncertain: [], ...over });
const SEND: UncertainSend = {
  dispatch_id: 'd-1', item: '<b>report.pdf</b>', kind: 'file', at: '2026-12-16T10:00:00+00:00', reason: 'the connection closed before the answer',
};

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
  it('says review is not active, or held, in words, with no cycle and no button', () => {
    for (const mode of ['dormant', 'blocked'] as const) {
      render(GoalReview, { ref: 'G-0007', review: view({ mode, cycle: null }), onChanged });
      expect(screen.getByText(REVIEW_MODE_TEXT[mode])).toBeTruthy();
      expect(screen.queryByRole('button')).toBeNull();
      cleanup();
    }
    render(GoalReview, { ref: 'G-0007', review: view({ mode: 'dormant', cycle: null, pending_restart: true }), onChanged });
    expect(screen.getByText(/It starts after the next restart of Nous/)).toBeTruthy();
  });

  it('shows the held cycle: state, round, why, findings and each check with its evidence', () => {
    render(GoalReview, { ref: 'G-0007', review: view(), onChanged });
    expect(screen.getByText('Held for you')).toBeTruthy();
    expect(screen.getByText('Cycle 1, round 2 of 2.')).toBeTruthy();
    expect(screen.getByText('Why it is held: round 2 did not pass')).toBeTruthy();
    expect(screen.getByText(HELD.findings[0])).toBeTruthy();
    const checks = screen.getByText('c2').closest('ul') as HTMLElement;
    expect([...checks.querySelectorAll('li')].map((li) => li.textContent?.replace(/\s+/g, ' ').trim())).toEqual([
      'c1 Passed Evidence: obs-call_1', 'c2 Failed Evidence: obs-call_2', 'c3 Not run',
    ]);
  });

  it('shows the reviewer\'s text as text, never as markup, and says how many are shown', () => {
    const hostile = '<img src=x onerror="alert(1)"><b>bold</b>';
    render(GoalReview, { ref: 'G-0007', review: view({ cycle: { ...HELD, findings: [hostile], findings_total: 30 } }), onChanged });
    expect(screen.getByText(hostile)).toBeTruthy();
    expect(document.querySelector('img')).toBeNull();
    expect(screen.getByText('Showing 1 of 30.')).toBeTruthy();
  });

  it('says when the emergency switch is off', () => {
    render(GoalReview, { ref: 'G-0007', review: view({ enabled: false, cycle: null }), onChanged });
    expect(screen.getByText(/The emergency switch is off/)).toBeTruthy();
  });

  it('offers Restart fixing only when it can restart', () => {
    render(GoalReview, { ref: 'G-0007', review: view({ cycle: { ...HELD, can_restart: false } }), onChanged });
    expect(screen.queryByRole('button', { name: 'Restart fixing' })).toBeNull();
  });

  it('asks first, then sends the cycle and version shown, and reads the goal again', async () => {
    render(GoalReview, { ref: 'G-0007', review: view(), onChanged });
    await fireEvent.click(screen.getByRole('button', { name: 'Restart fixing' }));
    expect(calls).toEqual([]);
    await fireEvent.click(screen.getByRole('button', { name: 'Yes, restart' }));
    await waitFor(() => expect(onChanged).toHaveBeenCalledTimes(1));
    expect(calls).toEqual([{ url: '/goals/G-0007/review/restart', method: 'POST', body: { n: 1, version: 3 } }]);
    expect((await screen.findByRole('status')).textContent).toBe('Cycle 2 started. The team works on the fixes.');
  });

  it('a stale click says the server\'s sentence and reads the goal again', async () => {
    reply = [409, { error: 'the cycle has moved on', code: 'stale' }];
    const { container } = render(GoalReview, { ref: 'G-0007', review: view(), onChanged });
    await fireEvent.click(screen.getByRole('button', { name: 'Restart fixing' }));
    await fireEvent.click(screen.getByRole('button', { name: 'Yes, restart' }));
    expect((await within(container).findByRole('alert')).textContent).toBe('The cycle has moved on.');
    expect(onChanged).toHaveBeenCalledTimes(1);
  });

  it('lists a send of unknown outcome as text with both answers, and asks before it records one', async () => {
    reply = [200, { dispatch_id: 'd-1', outcome: 'not_sent' }];
    const { container } = render(GoalReview, { ref: 'G-0007', review: view({ uncertain: [SEND] }), onChanged });
    expect(screen.getByText('Sends with an unknown outcome')).toBeTruthy();
    expect(screen.getByText('<b>report.pdf</b>')).toBeTruthy();
    expect(container.querySelector('.sends b')).toBeNull();
    expect(screen.getByText('the connection closed before the answer')).toBeTruthy();
    expect(screen.getByRole('button', { name: 'It arrived' })).toBeTruthy();
    await fireEvent.click(screen.getByRole('button', { name: 'It did not arrive' }));
    expect(screen.getByText('Record that it did not arrive? It is sent again.')).toBeTruthy();
    expect(calls).toEqual([]);
    await fireEvent.click(screen.getByRole('button', { name: 'Yes, record it' }));
    await waitFor(() => expect(onChanged).toHaveBeenCalledTimes(1));
    expect(calls).toEqual([{ url: '/goals/G-0007/review/resolve', method: 'POST', body: { dispatch_id: 'd-1', outcome: 'not_sent' } }]);
    expect((await screen.findByRole('status')).textContent).toBe('Recorded: it did not arrive. It is sent again.');
  });

  it('cancel takes the answer back without sending; a refusal says the server\'s sentence', async () => {
    reply = [409, { error: 'this send was already resolved', code: 'stale' }];
    const { container } = render(GoalReview, { ref: 'G-0007', review: view({ uncertain: [SEND] }), onChanged });
    await fireEvent.click(screen.getByRole('button', { name: 'It arrived' }));
    await fireEvent.click(screen.getByRole('button', { name: 'Cancel' }));
    expect(screen.getByRole('button', { name: 'It arrived' })).toBeTruthy();
    expect(calls).toEqual([]);
    await fireEvent.click(screen.getByRole('button', { name: 'It arrived' }));
    expect(screen.getByText('Record that it arrived? The delivery is released and not sent again.')).toBeTruthy();
    await fireEvent.click(screen.getByRole('button', { name: 'Yes, record it' }));
    expect((await within(container).findByRole('alert')).textContent).toBe('This send was already resolved.');
    expect(calls).toEqual([{ url: '/goals/G-0007/review/resolve', method: 'POST', body: { dispatch_id: 'd-1', outcome: 'sent' } }]);
  });

  it('shows no sends part when there is none', () => {
    render(GoalReview, { ref: 'G-0007', review: view(), onChanged });
    expect(screen.queryByText('Sends with an unknown outcome')).toBeNull();
    expect(screen.queryByRole('button', { name: 'It arrived' })).toBeNull();
  });
});
