import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { render, screen, cleanup } from '@testing-library/svelte';
import SaidDate from './SaidDate.svelte';

// The said-date setting over GET /admin/said-date, read only: it is changed on the Settings page (Phase 1b).

let calls: { method: string; url: string }[] = [];
let state = { enabled: false, render_enabled: true };
let refuseGet = false;

function reply(status: number, body: unknown) {
  return { ok: status < 400, status, text: async () => JSON.stringify(body) } as Response;
}

beforeEach(() => {
  calls = [];
  state = { enabled: false, render_enabled: true };
  refuseGet = false;
  vi.stubGlobal('fetch', vi.fn(async (url: string, init: RequestInit = {}) => {
    calls.push({ method: init.method ?? 'GET', url });
    return refuseGet ? reply(500, { error: 'down' }) : reply(200, state);
  }));
});

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

describe('SaidDate', () => {
  it('shows the value in words, what it does, and where it is changed', async () => {
    render(SaidDate);
    expect((await screen.findByText('Off')).tagName).toBe('P');
    expect(screen.getByRole('heading', { name: 'Date facts by when they were said' })).toBeTruthy();
    expect(screen.getByText("A fact with no date of its own shows the day it was mentioned, marked 'said'.")).toBeTruthy();
    expect(screen.getByText(/Fact dates are shown on this server/)).toBeTruthy();
    const link = screen.getByRole('link', { name: 'Change it on the Settings page' });
    expect(link.getAttribute('href')).toBe('#/settings');
  });

  it('offers no control and sends nothing but the read', async () => {
    state.enabled = true;
    render(SaidDate);
    await screen.findByText('On');
    expect(screen.queryByRole('radio')).toBeNull();
    expect(screen.queryByRole('button')).toBeNull();
    expect(calls).toEqual([{ method: 'GET', url: '/admin/said-date' }]);
  });

  it('says it changes nothing while fact dates are off', async () => {
    state.render_enabled = false;
    render(SaidDate);
    expect(await screen.findByText(/NOUS_TEMPORAL_RENDER_ENABLED is off/)).toBeTruthy();
  });

  it('a failed read says so and shows no value', async () => {
    refuseGet = true;
    render(SaidDate);
    expect((await screen.findByRole('alert')).textContent).toBe('Could not read the said-date setting.');
    expect(screen.queryByText('Off')).toBeNull();
  });
});
