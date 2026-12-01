import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { render, screen, fireEvent, waitFor, cleanup, within } from '@testing-library/svelte';
import Limits from '../Limits.svelte';
import { initRouter } from '../../lib/router';
import { change } from '../../lib/testing/autonomyFixtures';
import { homeRow, repositoriesRow, sandboxAnswer, sandboxGoalRow, sandboxModeRow } from '../../lib/testing/sandboxFixtures';
import type { EntryRow } from '../../lib/autonomy_settings';
import { goalChoices, sinceText, typedRepository, type SandboxAnswer } from '../../lib/sandbox_settings';

// The Sandbox tab over the /autonomy routes: the stand-in server answers as nous/api/autonomy_routes.py does, saves what
// it is sent, refuses a save from an older page with 409, and asks for a confirmation as the registry does.

type Answer = [number, unknown];
let calls: { method: string; url: string; body: unknown }[] = [];
let handlers: Record<string, (body: unknown) => Answer> = {};
let sandbox: SandboxAnswer;
const ASKS: Record<string, string> = {
  box_mode: 'The team may then run any command.', box_goal: '', box_home_mode: '', box_repositories: 'Commands may then push to it.',
};
const MOVED = 'This setting has changed since the page was read.';

function loosens(row: EntryRow, value: string | string[]): boolean {
  if (row.key === 'box_mode') return value === 'on';
  if (row.key !== 'box_repositories') return false;
  return (value as string[]).some((item) => !(row.value as string[]).includes(item));
}
function save(key: string) {
  return (body: unknown): Answer => {
    const { value, confirm, expected } = body as { value: string | string[]; confirm: boolean; expected: number | null };
    const row = sandbox.entries!.find((r) => r.key === key) as EntryRow;
    if (expected !== (row.last_change?.id ?? null)) return [409, { error: MOVED }];
    if (loosens(row, value) && !confirm) return [409, { error: ASKS[key], needs_confirm: true }];
    const entry: EntryRow = { ...row, value, source: 'owner', last_change: change({ id: 41, key, label: row.label, old: row.value, new: value }) };
    sandbox.entries = sandbox.entries!.map((r) => (r.key === key ? entry : r));
    return [200, { enabled: true, changed: true, entry }];
  };
}

beforeEach(() => {
  calls = [];
  sandbox = sandboxAnswer();
  handlers = {
    'GET /autonomy/sandbox': () => [200, sandbox],
    ...Object.fromEntries(Object.keys(ASKS).map((key) => [`PUT /autonomy/entries/${key}`, save(key)])),
  };
  vi.stubGlobal('fetch', vi.fn(async (url: string, init: RequestInit = {}) => {
    const method = init.method ?? 'GET';
    const body = typeof init.body === 'string' ? JSON.parse(init.body) : undefined;
    calls.push({ method, url, body });
    const handler = handlers[`${method} ${url}`];
    const [status, payload] = handler ? handler(body) : [500, { error: `unexpected ${method} ${url}` }];
    return new Response(JSON.stringify(payload), { status });
  }));
  location.hash = '#/limits/sandbox';
  initRouter();
});
afterEach(() => { cleanup(); vi.unstubAllGlobals(); });

const sent = () => calls.filter((c) => c.method === 'PUT').map((c) => [c.url, c.body]);
async function show(over: Partial<SandboxAnswer> = {}) {
  sandbox = sandboxAnswer(over);
  render(Limits);
  return (await screen.findByRole('heading', { name: 'Sandbox' })).closest('section') as HTMLElement;
}
const group = (where: HTMLElement, name: string) => within(where).getByRole('group', { name });
const radio = (where: HTMLElement, name: string, word: string) =>
  within(group(where, name)).getByRole('radio', { name: word }) as HTMLInputElement;
/** The question is open, and has the focus. */
const asking = () => waitFor(() => { expect(question()).toBeTruthy(); expect(document.activeElement).toBe(question()); });
const question = () => document.getElementById('box-ask') as HTMLElement;

describe('the Sandbox tab', () => {
  it('is one of the tabs and reads its settings', async () => {
    const card = await show();
    expect(screen.getByRole('link', { name: 'Sandbox' }).getAttribute('href')).toBe('#/limits/sandbox');
    expect(calls.map((c) => c.url)).toEqual(['/autonomy/sandbox']);
    expect(within(card).getByText('Off. No command can run.')).toBeTruthy();
    expect(card.querySelector('.status-pill')?.textContent).toBe('Off');
  });

  it.each([
    ['ok', 'Ready', 'status-pill--ok'], ['warn', 'Attention', 'status-pill--warn'], ['error', 'Not working', 'status-pill--bad'],
  ] as const)('says a %s state with a word and a colour', async (tone, word, colour) => {
    const card = await show({ status: { tone, text: 'A sentence.', since: '2026-11-30T09:31:00+00:00' } });
    const pill = card.querySelector('.status-pill') as HTMLElement;
    expect(pill.textContent).toBe(word);
    expect(pill.classList.contains(colour)).toBe(true);
    expect(within(card).getByText('A sentence. Since Nov 30 09:31 UTC.')).toBeTruthy();
  });

  it('asks before it is turned on, and sends it again only when that is confirmed', async () => {
    const card = await show();
    await fireEvent.click(radio(card, 'Use the sandbox', 'On'));
    await asking();
    expect(within(question()).getByText(ASKS.box_mode)).toBeTruthy();
    expect(radio(card, 'Use the sandbox', 'Off').checked).toBe(true);
    await fireEvent.click(within(question()).getByRole('button', { name: 'Turn on' }));
    await screen.findByText('On.');
    expect(radio(card, 'Use the sandbox', 'On').checked).toBe(true);
    expect(sent()).toEqual([
      ['/autonomy/entries/box_mode', { value: 'on', confirm: false, expected: null }],
      ['/autonomy/entries/box_mode', { value: 'on', confirm: true, expected: null }],
    ]);
  });

  it('leaves everything as it was when the question is cancelled', async () => {
    const card = await show();
    await fireEvent.click(radio(card, 'Use the sandbox', 'On'));
    await asking();
    await fireEvent.keyDown(question(), { key: 'Escape' });
    await waitFor(() => expect(question()).toBeNull());
    const off = radio(card, 'Use the sandbox', 'Off');
    expect(off.checked).toBe(true);
    await waitFor(() => expect(document.activeElement).toBe(off));
    expect(sent()).toHaveLength(1);
  });

  it('picks a goal', async () => {
    const card = await show();
    const select = within(card).getByRole('combobox', { name: 'Goal' }) as HTMLSelectElement;
    expect([...select.options].map((o) => o.textContent)).toEqual(['No goal', 'G-0012 Map the snow depth', 'G-0011 Read the old logs (draft)']);
    await fireEvent.change(select, { target: { value: 'G-0011' } });
    await screen.findByText('G-0011 is picked.');
    expect(select.value).toBe('G-0011');
  });

  it("shows the server's sentence when the goal cannot be changed, and the list as it was", async () => {
    const card = await show({ entries: [sandboxModeRow(), sandboxGoalRow({ value: 'G-0009' }), homeRow(), repositoriesRow()] });
    handlers['PUT /autonomy/entries/box_goal'] = () => [409, { error: 'The folder belongs to G-0009. Moving it comes later.' }];
    const select = within(card).getByRole('combobox', { name: 'Goal' }) as HTMLSelectElement;
    expect([...select.options].map((o) => o.value)).toEqual(['', 'G-0009', 'G-0012', 'G-0011']);
    await fireEvent.change(select, { target: { value: 'G-0012' } });
    const told = await screen.findByText('The folder belongs to G-0009. Moving it comes later.');
    expect(told.getAttribute('role')).toBe('alert');
    expect(select.value).toBe('G-0009');
  });

  it('says where a goal comes from when none can have it', async () => {
    const card = await show({ goals: [] });
    expect(within(card).getByText(/No goal can have the sandbox yet\./)).toBeTruthy();
    expect(within(card).getByRole('link', { name: 'Goals' }).getAttribute('href')).toBe('#/goals');
  });

  it('closes and opens the home network at once', async () => {
    const card = await show();
    await fireEvent.click(radio(card, 'Home network', 'Closed'));
    await screen.findByText('Closed.');
    await fireEvent.click(radio(card, 'Home network', 'Open'));
    await screen.findByText('Open.');
    expect(question()).toBeNull();
    expect(sent()).toEqual([
      ['/autonomy/entries/box_home_mode', { value: 'closed', confirm: false, expected: null }],
      ['/autonomy/entries/box_home_mode', { value: 'open', confirm: false, expected: 41 }],
    ]);
  });

  it('shows a home switch that was refused as it was', async () => {
    const card = await show();
    handlers['PUT /autonomy/entries/box_home_mode'] = () => [503, { error: 'Not now.' }];
    await fireEvent.click(radio(card, 'Home network', 'Closed'));
    await screen.findByText('Not now.');
    expect(radio(card, 'Home network', 'Open').checked).toBe(true);
  });

  it('adds a repository after the question, with its spelling, and removes one at once', async () => {
    const card = await show();
    expect(within(card).getByText('No repository yet.')).toBeTruthy();
    const input = within(card).getByRole('textbox', { name: 'Add a repository' }) as HTMLInputElement;
    await fireEvent.input(input, { target: { value: ' https://code.example/Owner/Name.git ' } });
    await fireEvent.click(within(card).getByRole('button', { name: 'Add' }));
    await asking();
    expect(input.value).not.toBe('');
    await fireEvent.click(within(question()).getByRole('button', { name: 'Add it' }));
    await screen.findByText('Owner/Name added.');
    expect(input.value).toBe('');
    await fireEvent.click(within(card).getByRole('button', { name: 'Remove Owner/Name' }));
    await screen.findByText('Owner/Name removed.');
    expect(sent().map(([, body]) => body)).toEqual([
      { value: ['Owner/Name'], confirm: false, expected: null },
      { value: ['Owner/Name'], confirm: true, expected: null },
      { value: [], confirm: false, expected: 41 },
    ]);
  });

  it('adds to the repositories there are', async () => {
    const card = await show({ entries: [sandboxModeRow(), sandboxGoalRow(), homeRow(), repositoriesRow({ value: ['a/b'] })] });
    await fireEvent.input(within(card).getByRole('textbox', { name: 'Add a repository' }), { target: { value: 'c/d' } });
    await fireEvent.click(within(card).getByRole('button', { name: 'Add' }));
    await asking();
    expect(sent()).toEqual([['/autonomy/entries/box_repositories', { value: ['a/b', 'c/d'], confirm: false, expected: null }]]);
  });

  it('keeps what was typed when it is refused, and says why', async () => {
    const card = await show();
    handlers['PUT /autonomy/entries/box_repositories'] = () => [400, { error: 'Write each repository as owner/name' }];
    const input = within(card).getByRole('textbox', { name: 'Add a repository' }) as HTMLInputElement;
    await fireEvent.input(input, { target: { value: 'name' } });
    await fireEvent.click(within(card).getByRole('button', { name: 'Add' }));
    expect(await screen.findByText('Write each repository as owner/name.')).toBeTruthy();
    expect(input.value).toBe('name');
  });

  it('asks from the change the page showed, also when the page was read again before the answer', async () => {
    const card = await show();
    await fireEvent.click(radio(card, 'Use the sandbox', 'On'));
    await asking();
    sandbox = sandboxAnswer({ entries: [sandboxModeRow({ last_change: change({ id: 50, key: 'box_mode' }) }), sandboxGoalRow(), homeRow(), repositoriesRow()] });
    await fireEvent.click(screen.getByRole('button', { name: 'Refresh' }));
    await within(card).findByText(/^Changed /);
    await fireEvent.click(within(question()).getByRole('button', { name: 'Turn on' }));
    expect(await screen.findByText(MOVED)).toBeTruthy();
    expect(sent().at(-1)).toEqual(['/autonomy/entries/box_mode', { value: 'on', confirm: true, expected: null }]);
  });

  it('shows markup of the server as text', async () => {
    const card = await show({
      goals: [{ ref: 'G-0012', title: '<img src=x>', state: 'active' }], status: { tone: 'warn', text: '<b>x</b>', since: null },
    });
    expect(card.querySelector('img, b')).toBeNull();
    expect(within(card).getByText('<b>x</b>')).toBeTruthy();
  });

  it.each([
    [200, { enabled: false }, 'Autonomy settings are off on this server.'],
    [200, { enabled: true, loaded: false, message: 'They could not be read.' }, 'They could not be read.'],
    [403, { error: 'no' }, 'Sign in through the login page to see and change these settings.'],
    [404, { error: 'no' }, 'Limits and tools are not available on this server.'],
    [500, { error: 'no' }, 'Could not load the settings: no.'],
  ])('answers %s without a control', async (status, body, words) => {
    handlers['GET /autonomy/sandbox'] = () => [status, body];
    render(Limits);
    expect(await screen.findByText(words)).toBeTruthy();
    expect(document.querySelector('input, select')).toBeNull();
  });
});

describe('its words', () => {
  it('takes a repository with or without the address of its page', () => {
    for (const text of ['Owner/Name', ' Owner/Name/ ', 'https://code.example/Owner/Name', 'http://code.example/Owner/Name.git']) {
      expect(typedRepository(text)).toBe('Owner/Name');
    }
    expect(typedRepository('  ')).toBe('');
  });
  it('offers the picked goal once', () => {
    const goals = [{ ref: 'G-0012', title: 'T', state: 'active' }];
    expect(goalChoices('G-0012', goals).map((g) => g.ref)).toEqual(['', 'G-0012']);
    expect(goalChoices('G-0001', goals).map((g) => g.ref)).toEqual(['', 'G-0001', 'G-0012']);
  });
  it('says since when only where that is known', () => {
    expect(sinceText({ text: 'A.', since: null })).toBe('A.');
  });
});
