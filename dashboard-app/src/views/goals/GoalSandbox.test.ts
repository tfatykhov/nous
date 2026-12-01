import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { render, screen, fireEvent, waitFor, cleanup, within } from '@testing-library/svelte';
import GoalSandbox from './GoalSandbox.svelte';
import { SANDBOX_WORDS, goalSandbox } from '../../lib/testing/sandboxFixtures';
import type { GoalSandbox as Own } from '../../lib/goals';

// F125: what a goal has of the sandbox, over PUT /goals/{ref}/sandbox. The stand-in server keeps what it is sent and asks
// for a confirmation as nous/autonomy/sandbox.py does.

let calls: { method: string; url: string; body: unknown }[] = [];
let own: Own;
let answer: [number, unknown] | null = null;
let view: ReturnType<typeof render>;
const ASKS = 'Commands may then do more.';
const onChanged = vi.fn(async () => { await view.rerender({ goal: { ref: 'G-0012', sandbox: own }, onChanged }); });

beforeEach(() => {
  calls = [];
  answer = null;
  own = goalSandbox();
  onChanged.mockClear();
  vi.stubGlobal('fetch', vi.fn(async (url: string, init: RequestInit = {}) => {
    const body = JSON.parse(String(init.body)) as { on: boolean; home_open: boolean; repositories: string[]; confirm: boolean };
    calls.push({ method: init.method ?? 'GET', url, body });
    const loosens = (body.on && !own.allowed) || body.repositories.some((r) => !own.repositories.includes(r));
    let [status, payload]: [number, unknown] = answer ?? [200, { enabled: true }];
    if (!answer && loosens && !body.confirm) [status, payload] = [409, { error: ASKS, needs_confirm: true }];
    else if (!answer) own = { ...own, allowed: body.on, home_open: body.home_open, repositories: body.repositories };
    return new Response(JSON.stringify(payload), { status });
  }));
});
afterEach(() => { cleanup(); vi.unstubAllGlobals(); });

function show(over: Partial<Own> = {}) {
  own = goalSandbox(over);
  view = render(GoalSandbox, { goal: { ref: 'G-0012', sandbox: own }, onChanged });
  return document.querySelector('[data-section="goal-sandbox"]') as HTMLElement;
}
const group = (name: string) => screen.getByRole('group', { name });
const radio = (name: string, word: string) => within(group(name)).getByRole('radio', { name: word }) as HTMLInputElement;
const question = () => document.getElementById('goal-x.G-0012.ask') as HTMLElement;
const asking = () => waitFor(() => { expect(question()).toBeTruthy(); expect(document.activeElement).toBe(question()); });
const bodies = () => calls.map((c) => c.body);

describe("a goal's part of the sandbox", () => {
  it('says what allowing it means, and shows the rest only once it is allowed', async () => {
    const where = show();
    expect(within(where).getByText(SANDBOX_WORDS.says)).toBeTruthy();
    expect(radio(SANDBOX_WORDS.label, 'Off').checked).toBe(true);
    expect(within(where).queryByText('Home network')).toBeNull();
    await view.rerender({ goal: { ref: 'G-0012', sandbox: goalSandbox({ allowed: true }) }, onChanged });
    expect(radio('Home network', 'Open').checked).toBe(true);
    expect(within(where).getByText('No repository yet.')).toBeTruthy();
  });

  it('asks before it is allowed, and sends it again only when that is confirmed', async () => {
    show();
    await fireEvent.click(radio(SANDBOX_WORDS.label, 'On'));
    await asking();
    expect(within(question()).getByText(ASKS)).toBeTruthy();
    expect(radio(SANDBOX_WORDS.label, 'Off').checked).toBe(true);
    await fireEvent.click(within(question()).getByRole('button', { name: 'Allow it' }));
    const said = await screen.findByText('The team may use the sandbox.');
    await waitFor(() => expect(document.activeElement).toBe(said));
    expect(radio(SANDBOX_WORDS.label, 'On').checked).toBe(true);
    const body = { on: true, home_open: true, repositories: [] };
    expect(calls.map((c) => [c.method, c.url])).toEqual([['PUT', '/goals/G-0012/sandbox'], ['PUT', '/goals/G-0012/sandbox']]);
    expect(bodies()).toEqual([{ ...body, confirm: false }, { ...body, confirm: true }]);
    expect(onChanged).toHaveBeenCalledTimes(1);
  });

  it('leaves everything as it was when the question is cancelled', async () => {
    show();
    await fireEvent.click(radio(SANDBOX_WORDS.label, 'On'));
    await asking();
    await fireEvent.keyDown(question(), { key: 'Escape' });
    await waitFor(() => expect(question()).toBeNull());
    expect(radio(SANDBOX_WORDS.label, 'Off').checked).toBe(true);
    await waitFor(() => expect(document.activeElement).toBe(radio(SANDBOX_WORDS.label, 'Off')));
    expect(onChanged).not.toHaveBeenCalled();
  });

  it('is taken back, and its home network closed and opened, at once', async () => {
    show({ allowed: true, repositories: ['a/b'] });
    await fireEvent.click(radio('Home network', 'Closed'));
    await screen.findByText('Closed.');
    expect(radio('Home network', 'Closed').checked).toBe(true);
    await fireEvent.click(radio('Home network', 'Open'));
    await screen.findByText('Open.');
    await fireEvent.click(radio(SANDBOX_WORDS.label, 'Off'));
    await screen.findByText('The team may not use the sandbox any more.');
    expect(bodies()).toEqual([
      { on: true, home_open: false, repositories: ['a/b'], confirm: false },
      { on: true, home_open: true, repositories: ['a/b'], confirm: false },
      { on: false, home_open: true, repositories: ['a/b'], confirm: false },
    ]);
    expect(own.repositories).toEqual(['a/b']); // kept for when it is allowed again
  });

  it('adds a repository after the question, with its spelling, and removes one at once', async () => {
    const where = show({ allowed: true, repositories: ['a/b'] });
    const input = within(where).getByRole('textbox', { name: 'Add a repository' }) as HTMLInputElement;
    await fireEvent.input(input, { target: { value: ' https://code.example/Owner/Name.git ' } });
    await fireEvent.click(within(where).getByRole('button', { name: 'Add' }));
    await asking();
    expect(input.value).not.toBe('');
    await fireEvent.click(within(question()).getByRole('button', { name: 'Add it' }));
    await screen.findByText('Owner/Name added.');
    expect(input.value).toBe('');
    await fireEvent.click(within(where).getByRole('button', { name: 'Remove a/b' }));
    await screen.findByText('a/b removed.');
    expect(own.repositories).toEqual(['Owner/Name']);
  });

  it('shows a refusal, and what was typed and chosen as it was', async () => {
    const where = show({ allowed: true });
    answer = [409, { error: 'Write each repository as owner/name' }];
    const input = within(where).getByRole('textbox', { name: 'Add a repository' }) as HTMLInputElement;
    await fireEvent.input(input, { target: { value: 'name' } });
    await fireEvent.click(within(where).getByRole('button', { name: 'Add' }));
    const said = await screen.findByText('Write each repository as owner/name.');
    expect(said.getAttribute('role')).toBe('alert');
    expect(input.value).toBe('name');
    answer = [503, { error: 'Not now.' }];
    await fireEvent.click(radio('Home network', 'Closed'));
    await waitFor(() => expect(radio('Home network', 'Open').checked).toBe(true));
  });

  it('says that the sandbox is off, with the way to its switch, and can be set all the same', () => {
    const where = show({ on: false });
    expect(within(where).getByText(/The sandbox is off\./)).toBeTruthy();
    expect(within(where).getByRole('link', { name: 'Limits and tools, Sandbox' }).getAttribute('href')).toBe('#/limits/sandbox');
    expect(radio(SANDBOX_WORDS.label, 'On').disabled).toBe(false);
    cleanup();
    expect(within(show()).queryByText(/The sandbox is off\./)).toBeNull();
  });

  it('cannot be changed for a finished goal, and says that the files stay', () => {
    const where = show({ allowed: true, can_edit: false });
    expect(where.querySelector('input, button')).toBeNull();
    expect(within(where).getByText('This goal is finished. Its files in the sandbox stay.')).toBeTruthy();
  });

  it('carries nothing over to another goal', async () => {
    const where = show({ allowed: true });
    await fireEvent.input(within(where).getByRole('textbox', { name: 'Add a repository' }), { target: { value: 'a/b' } });
    await fireEvent.click(within(where).getByRole('button', { name: 'Add' }));
    await asking();
    await view.rerender({ goal: { ref: 'G-0013', sandbox: goalSandbox({ allowed: true }) }, onChanged });
    expect(document.querySelector('.ask')).toBeNull();
    expect((within(where).getByRole('textbox', { name: 'Add a repository' }) as HTMLInputElement).value).toBe('');
  });

  it('shows markup of the server as text', () => {
    const where = show({ allowed: true, says: '<b>x</b>', repositories: ['a/<i>b'] });
    expect(where.querySelector('b, i')).toBeNull();
    expect(within(where).getByText('<b>x</b>')).toBeTruthy();
  });
});
