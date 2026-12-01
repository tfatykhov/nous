import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { render, screen, fireEvent, waitFor, cleanup, within } from '@testing-library/svelte';
import Limits from '../Limits.svelte';
import { initRouter } from '../../lib/router';
import { change } from '../../lib/testing/autonomyFixtures';
import { homeRow, sandboxAnswer, sandboxModeRow } from '../../lib/testing/sandboxFixtures';
import type { EntryRow } from '../../lib/autonomy_settings';
import { sinceText, typedRepositories, typedRepository, type SandboxAnswer } from '../../lib/sandbox_settings';

// The Sandbox tab over the /autonomy routes: the stand-in server answers as nous/api/autonomy_routes.py does, saves what
// it is sent, refuses a save from an older page with 409, and asks for a confirmation as the registry does.

type Answer = [number, unknown];
let calls: { method: string; url: string; body: unknown }[] = [];
let handlers: Record<string, (body: unknown) => Answer> = {};
let sandbox: SandboxAnswer;
const ASKS: Record<string, string> = {
  box_mode: 'The teams may then run any command.', box_home_mode: '',
};
const MOVED = 'This setting has changed since the page was read.';

function loosens(row: EntryRow, value: string | string[]): boolean {
  return row.key === 'box_mode' && value === 'on';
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

  it('lists the goals that may use it, each with a way to its page and what is known of it', async () => {
    const card = await show();
    const list = within(card).getByRole('list', { name: 'Goals that may use it' });
    const [first, second] = within(list).getAllByRole('listitem');
    expect(within(first).getByRole('link', { name: 'G-0012' }).getAttribute('href')).toBe('#/goals/g/G-0012');
    expect(first.textContent).toContain('Map the snow depth');
    expect(within(first).getByText('Active')).toBeTruthy();
    expect(within(first).getByText('Home network open. 2 repositories. Last snapshot Nov 30 09:31 UTC. A command is running.')).toBeTruthy();
    expect(within(second).getByText('Draft')).toBeTruthy();
    expect(within(second).getByText('Home network closed. No snapshot yet.')).toBeTruthy();
    expect(within(list).queryByText(/No new snapshot/)).toBeNull();
  });

  it('says why a goal has no new snapshot', async () => {
    const goal = { ...sandboxAnswer().goals![0], repositories: 1, running: false, no_snapshot: 'the disk of the snapshots is full' };
    const card = await show({ goals: [goal] });
    expect(within(card).getByText('No new snapshot is made: the disk of the snapshots is full.')).toBeTruthy();
    expect(within(card).getByText(/ 1 repository\. /)).toBeTruthy();
  });

  it('says where a goal is allowed it when none is', async () => {
    const card = await show({ goals: [] });
    expect(within(card).getByText(/^None yet\. You allow it on the page of a goal with a team/)).toBeTruthy();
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

  it('asks from the change the page showed, also when the page was read again before the answer', async () => {
    const card = await show();
    await fireEvent.click(radio(card, 'Use the sandbox', 'On'));
    await asking();
    sandbox = sandboxAnswer({ entries: [sandboxModeRow({ last_change: change({ id: 50, key: 'box_mode' }) }), homeRow()] });
    await fireEvent.click(screen.getByRole('button', { name: 'Refresh' }));
    await within(card).findByText(/^Changed /);
    await fireEvent.click(within(question()).getByRole('button', { name: 'Turn on' }));
    expect(await screen.findByText(MOVED)).toBeTruthy();
    expect(sent().at(-1)).toEqual(['/autonomy/entries/box_mode', { value: 'on', confirm: true, expected: null }]);
  });

  it('shows markup of the server as text', async () => {
    const card = await show({
      goals: [{ ...sandboxAnswer().goals![0], title: '<img src=x>', no_snapshot: '<i>y</i>' }], status: { tone: 'warn', text: '<b>x</b>', since: null },
    });
    expect(card.querySelector('img, b, i')).toBeNull();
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
  it('takes the repositories of a form one in a line, each once', () => {
    expect(typedRepositories(' a/b \n\nhttps://code.example/c/d.git, a/b\n')).toEqual(['a/b', 'c/d']);
    expect(typedRepositories('')).toEqual([]);
  });
  it('says since when only where that is known', () => {
    expect(sinceText({ text: 'A.', since: null })).toBe('A.');
  });
});
