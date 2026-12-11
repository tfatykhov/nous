import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { render, screen, fireEvent, cleanup } from '@testing-library/svelte';
import SaidDate from './SaidDate.svelte';

// The said-date card over GET and POST /admin/said-date; the stand-in server answers as nous/api/rest.py does. With the
// settings store off (settings_page false) the card is the switch; on, it shows the value and links to the Settings page.

let calls: { method: string; url: string; body: unknown }[] = [];
let state = { enabled: false, render_enabled: true, settings_page: false };
let refusePost = false;
let refuseGet = false;
let notStored = false;
let networkDown = false;

function reply(status: number, body: unknown) {
  return { ok: status < 400, status, text: async () => JSON.stringify(body) } as Response;
}

beforeEach(() => {
  calls = [];
  state = { enabled: false, render_enabled: true, settings_page: false };
  refusePost = false;
  refuseGet = false;
  notStored = false;
  networkDown = false;
  vi.stubGlobal('fetch', vi.fn(async (url: string, init: RequestInit = {}) => {
    const method = init.method ?? 'GET';
    const body = typeof init.body === 'string' ? JSON.parse(init.body) : undefined;
    calls.push({ method, url, body });
    if (method === 'GET') return refuseGet ? reply(500, { error: 'down' }) : reply(200, state);
    if (networkDown) throw new TypeError('Failed to fetch');
    if (refusePost) return reply(400, { error: 'enabled must be true or false' });
    state = { ...state, enabled: (body as { enabled: boolean }).enabled };
    return reply(200, { ...state, persisted: !notStored });
  }));
});

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

describe('SaidDate with the settings store off', () => {
  it('shows the saved value and says the fact dates it needs are shown', async () => {
    render(SaidDate);
    const off = await screen.findByRole('radio', { name: 'Off' });
    expect((off as HTMLInputElement).checked).toBe(true);
    expect(screen.getByRole('heading', { name: 'Date facts by when they were said' })).toBeTruthy();
    expect(screen.getByText("A fact with no date of its own shows the day it was mentioned, marked 'said'.")).toBeTruthy();
    expect(screen.getByText(/Fact dates are shown on this server/)).toBeTruthy();
    expect(screen.queryByRole('link', { name: 'Change it on the Settings page' })).toBeNull();
  });

  it('says it changes nothing while fact dates are off', async () => {
    state.render_enabled = false;
    render(SaidDate);
    expect(await screen.findByText(/NOUS_TEMPORAL_RENDER_ENABLED is off/)).toBeTruthy();
  });

  it('turning it on posts the choice, shows On and says when it applies', async () => {
    render(SaidDate);
    await fireEvent.click(await screen.findByRole('radio', { name: 'On' }));
    expect(await screen.findByRole('status')).toHaveProperty('textContent', 'On. The next recall shows said dates.');
    expect(calls.at(-1)).toEqual({ method: 'POST', url: '/admin/said-date', body: { enabled: true } });
    expect((screen.getByRole('radio', { name: 'On' }) as HTMLInputElement).checked).toBe(true);
  });

  it("a refused change keeps the old value and shows the server's own words", async () => {
    refusePost = true;
    render(SaidDate);
    await fireEvent.click(await screen.findByRole('radio', { name: 'On' }));
    expect((await screen.findByRole('status')).textContent).toBe('Not saved. enabled must be true or false.');
    expect((screen.getByRole('radio', { name: 'Off' }) as HTMLInputElement).checked).toBe(true);
  });

  it('a lost answer reads differently from a refusal', async () => {
    networkDown = true;
    render(SaidDate);
    await fireEvent.click(await screen.findByRole('radio', { name: 'On' }));
    expect((await screen.findByRole('status')).textContent).toBe(
      'Not saved. No answer came back. Refresh the page before trying again.',
    );
  });

  it('a change the server could not store says it holds only until a restart', async () => {
    notStored = true;
    render(SaidDate);
    await fireEvent.click(await screen.findByRole('radio', { name: 'On' }));
    expect((await screen.findByRole('status')).textContent).toBe('On now, but not saved for the next restart. Try again.');
    expect((screen.getByRole('radio', { name: 'On' }) as HTMLInputElement).checked).toBe(true);
  });

  it('Save again sends the same value once more and goes away once it is stored', async () => {
    notStored = true;
    render(SaidDate);
    expect(screen.queryByRole('button', { name: 'Save again' })).toBeNull();
    await fireEvent.click(await screen.findByRole('radio', { name: 'On' }));
    await fireEvent.click(await screen.findByRole('button', { name: 'Save again' }));
    expect(calls.filter((c) => c.method === 'POST').map((c) => c.body)).toEqual([{ enabled: true }, { enabled: true }]);
    await screen.findByRole('button', { name: 'Save again' }); // still not stored: it stays
    notStored = false;
    await fireEvent.click(screen.getByRole('button', { name: 'Save again' }));
    expect((await screen.findByRole('status')).textContent).toBe('On. The next recall shows said dates.');
    expect(screen.queryByRole('button', { name: 'Save again' })).toBeNull();
  });

  it('a failed read says so and shows no switch', async () => {
    refuseGet = true;
    render(SaidDate);
    expect((await screen.findByRole('alert')).textContent).toBe('Could not read the said-date setting.');
    expect(screen.queryByRole('radio')).toBeNull();
  });
});

describe('SaidDate with the settings store on', () => {
  beforeEach(() => {
    state.settings_page = true;
  });

  it('shows the value in words, what it does, and where it is changed', async () => {
    render(SaidDate);
    expect((await screen.findByText('Off')).tagName).toBe('P');
    expect(screen.getByRole('heading', { name: 'Date facts by when they were said' })).toBeTruthy();
    expect(screen.getByText("A fact with no date of its own shows the day it was mentioned, marked 'said'.")).toBeTruthy();
    const link = screen.getByRole('link', { name: 'Change it on the Settings page' });
    expect(link.getAttribute('href')).toBe('#/settings');
  });

  it('offers no control and sends nothing but the read', async () => {
    state.enabled = true;
    render(SaidDate);
    await screen.findByText('On');
    expect(screen.queryByRole('radio')).toBeNull();
    expect(screen.queryByRole('button')).toBeNull();
    expect(calls).toEqual([{ method: 'GET', url: '/admin/said-date', body: undefined }]);
  });

  it('says it changes nothing while fact dates are off', async () => {
    state.render_enabled = false;
    render(SaidDate);
    expect(await screen.findByText(/NOUS_TEMPORAL_RENDER_ENABLED is off/)).toBeTruthy();
    expect(screen.queryByRole('radio')).toBeNull();
  });
});
