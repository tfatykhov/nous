import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { render, screen, fireEvent, waitFor, cleanup, within } from '@testing-library/svelte';
import GoalSandbox from './GoalSandbox.svelte';
import { SANDBOX_WORDS, goalSandbox } from '../../lib/testing/sandboxFixtures';
import type { GoalSandbox as Own } from '../../lib/goals';

// F125: what a goal has of the sandbox, over PUT /goals/{ref}/sandbox. The stand-in server keeps what it is sent, refuses
// one that was made for something else, and asks for a confirmation, as nous/goals/store.py does.

type Part = { net?: string; allow?: string[]; on: boolean; home_open: boolean; repositories: string[]; merge: string[]; make_repositories: boolean | null };
const CHANGED = "This goal's sandbox has changed since the page was read. Look at it and try again.";
const partOf = (o: Own): Part => ({
  net: o.net, allow: o.allow, on: o.allowed, home_open: o.home_open, repositories: o.repositories, merge: o.merge, make_repositories: o.make_repositories,
});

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
    const body = JSON.parse(String(init.body)) as Part & { was: Part; confirm: boolean };
    calls.push({ method: init.method ?? 'GET', url, body });
    const loosens = (body.on && !own.allowed) || body.repositories.some((r) => !own.repositories.includes(r))
      || body.merge.some((r) => !own.merge.includes(r)) || (body.make_repositories === true && own.make_repositories !== true)
      // Following a Team tab that says yes, where the team could not make repositories before.
      || (body.on && body.make_repositories === null && own.make_default && !(own.allowed && (own.make_repositories ?? true)));
    let [status, payload]: [number, unknown] = answer ?? [200, { enabled: true }];
    if (!answer && JSON.stringify(body.was) !== JSON.stringify(partOf(own))) [status, payload] = [409, { error: CHANGED }];
    else if (!answer && loosens && !body.confirm) [status, payload] = [409, { error: ASKS, needs_confirm: true }];
    else if (!answer) {
      own = { ...own, allowed: body.on, home_open: body.home_open, repositories: body.repositories, merge: body.merge, make_repositories: body.make_repositories };
    }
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
const wasOf = (n: number) => (calls[n].body as { was: Part }).was;

describe("a goal's part of the sandbox", () => {
  it('adds preset host names to the custom list and shows counts for this goal', async () => {
    show({ allowed: true, net: 'allowlist', allow: ['example.org'], sites: { reached: { 'example.org': 4 }, refused: { 'other.org': 2 } } });
    expect(radio('Internet', 'Only these sites').checked).toBe(true);
    expect(screen.getByText('other.org (2)')).toBeTruthy();
    await fireEvent.click(screen.getByRole('button', { name: 'Python' }));
    await fireEvent.click(screen.getByRole('button', { name: 'Save sites' }));
    await waitFor(() => expect(calls[0].body).toMatchObject({
      net: 'allowlist', allow: ['example.org', 'pypi.org', 'files.pythonhosted.org'],
    }));
  });

  it('saves the redirect hosts used for Docker layers and GitHub releases', async () => {
    show({ allowed: true, net: 'allowlist', allow: [] });
    for (const name of ['Docker Hub', 'GitHub reads']) {
      await fireEvent.click(screen.getByRole('button', { name }));
    }
    await fireEvent.click(screen.getByRole('button', { name: 'Save sites' }));
    await waitFor(() => expect(calls[0].body).toMatchObject({
      allow: expect.arrayContaining(['production.cloudfront.docker.com', 'release-assets.githubusercontent.com']),
    }));
  });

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
    const body = { on: true, home_open: true, repositories: [], merge: [], make_repositories: null };
    expect(calls.map((c) => [c.method, c.url])).toEqual([['PUT', '/goals/G-0012/sandbox'], ['PUT', '/goals/G-0012/sandbox']]);
    const was = { on: false, home_open: true, repositories: [], merge: [], make_repositories: null };
    expect(bodies()).toEqual([{ ...body, was, confirm: false }, { ...body, was, confirm: true }]);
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
    const [open, closed] = [true, false].map((home_open) => ({ on: true, home_open, repositories: ['a/b'], merge: [], make_repositories: null }));
    expect(bodies()).toEqual([
      { ...closed, was: open, confirm: false },
      { ...open, was: closed, confirm: false },
      { ...open, on: false, was: open, confirm: false },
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

  it('allows merging in a repository after the question, stops it at once, and a removed one takes it along', async () => {
    const where = show({ allowed: true, repositories: ['o/Site', 'c/d'] });
    expect(within(where).getByText(/Allow merging: its commands may open a pull request/)).toBeTruthy();
    const allow = within(where).getByRole('button', { name: 'Allow merging in o/Site' });
    await fireEvent.click(allow);
    await asking();
    // The question stands between the list and the form that adds one, and Escape goes back to the button.
    expect(question().compareDocumentPosition(within(where).getByRole('list', { name: 'Repositories' })) & Node.DOCUMENT_POSITION_PRECEDING).toBeTruthy();
    expect(question().compareDocumentPosition(within(where).getByRole('textbox')) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
    await fireEvent.keyDown(question(), { key: 'Escape' });
    await waitFor(() => expect(document.activeElement).toBe(allow));
    await fireEvent.click(allow);
    await asking();
    expect(own.merge).toEqual([]);
    await fireEvent.click(within(question()).getByRole('button', { name: 'Allow merging' }));
    await screen.findByText('o/Site: may merge.');
    expect(own.merge).toEqual(['o/Site']);
    expect(within(where).getByText('May merge')).toBeTruthy();
    await fireEvent.click(within(where).getByRole('button', { name: 'Stop merging in o/Site' }));
    await screen.findByText('o/Site: merging stopped.');
    expect(own.merge).toEqual([]);
    own = { ...own, merge: ['o/Site'] };
    await view.rerender({ goal: { ref: 'G-0012', sandbox: own }, onChanged });
    await fireEvent.click(within(where).getByRole('button', { name: 'Remove o/Site' }));
    await screen.findByText('o/Site removed.');
    expect([own.repositories, own.merge]).toEqual([['c/d'], []]);
    const last = calls[calls.length - 1].body as Part & { was: Part };
    expect(last.was.merge).toEqual(['o/Site']);
  });

  it.each([
    ['its sandbox was turned off', { allowed: false }, false],
    ['its home network was closed', { home_open: false }, false],
    ['its home network was closed, and the page has read it', { home_open: false }, true],
  ])('a question left open is not confirmed for something else: meanwhile %s', async (_what, meanwhile, read) => {
    const where = show({ allowed: true });
    await fireEvent.input(within(where).getByRole('textbox', { name: 'Add a repository' }), { target: { value: 'a/b' } });
    await fireEvent.click(within(where).getByRole('button', { name: 'Add' }));
    await asking();
    own = { ...own, ...meanwhile }; // from another device
    if (read) await view.rerender({ goal: { ref: 'G-0012', sandbox: own }, onChanged });
    await fireEvent.click(within(question()).getByRole('button', { name: 'Add it' }));
    const said = await screen.findByText(CHANGED);
    expect(said.getAttribute('role')).toBe('alert');
    await waitFor(() => expect(document.activeElement).toBe(said));
    expect(wasOf(1)).toEqual({ on: true, home_open: true, repositories: [], merge: [], make_repositories: null });
    expect(own).toMatchObject({ ...meanwhile, repositories: [] });
    expect(radio(SANDBOX_WORDS.label, own.allowed ? 'On' : 'Off').checked).toBe(true);
    expect(question()).toBeNull();
  });

  it('is refused and read again when the page is older than a change', async () => {
    show({ allowed: true });
    own = { ...own, repositories: ['c/d'] };
    await fireEvent.click(radio('Home network', 'Closed'));
    await screen.findByText(CHANGED);
    expect(own.home_open).toBe(true);
    expect(await screen.findByText('c/d')).toBeTruthy();
    await fireEvent.click(radio('Home network', 'Closed'));
    await screen.findByText('Closed.');
    expect(own.repositories).toEqual(['c/d']);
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

  it('cannot be changed for a finished goal, and says what it had', () => {
    const where = show({ allowed: true, can_edit: false, home_open: false, repositories: ['a/b', 'c/d'] });
    expect(where.querySelector('input, button')).toBeNull();
    expect(where.textContent?.trim()).toBe(
      'This goal is finished. Its team was allowed the sandbox. Home network closed. Repositories: a/b, c/d. Its files there stay.',
    );
    cleanup();
    expect(show({ allowed: true, can_edit: false, repositories: ['a/b'], merge: ['a/b'] }).textContent).toContain(
      'Repositories: a/b. It could merge in a/b. Its files there stay.',
    );
    cleanup();
    expect(show({ allowed: true, can_edit: false }).textContent).toContain('Home network open. No repository. Its files there stay.');
    cleanup();
    const never = show({ can_edit: false });
    expect(never.textContent?.trim()).toBe('This goal is finished. Its team was not allowed the sandbox when it ended.');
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

  it("says whether its team may make repositories: as the Team tab says until it is set, and asks before yes", async () => {
    const where = show({ allowed: true, account: 'nous-bot' });
    const label = 'Its team may make repositories';
    expect(radio(label, 'As the Team tab').checked).toBe(true);
    expect(within(where).getByText(/Up to 3 private repositories under nous-bot, with names it chooses\. None is ever deleted or renamed\. The Team tab says yes\./)).toBeTruthy();
    await fireEvent.click(radio(label, 'Yes'));
    await asking();
    expect(radio(label, 'As the Team tab').checked).toBe(true);
    await fireEvent.click(within(question()).getByRole('button', { name: 'Allow it' }));
    await screen.findByText('Its team may make repositories.');
    expect(radio(label, 'Yes').checked).toBe(true);
    await fireEvent.click(radio(label, 'No'));
    await screen.findByText('Its team may not make repositories.');
    await fireEvent.click(radio(label, 'As the Team tab')); // the Team tab says yes: asked too
    await asking();
    await fireEvent.click(within(question()).getByRole('button', { name: 'Allow it' }));
    await screen.findByText('Its team makes repositories as the Team tab says.');
    expect(bodies().map((b) => (b as Part).make_repositories)).toEqual([true, true, false, null, null]);
    expect(bodies().map((b) => (b as { confirm: boolean }).confirm)).toEqual([false, true, false, false, true]);
  });

  it('names the repositories its team made, and the account once the relay says it', () => {
    const where = show({ allowed: true, repositories: ['nous-bot/site', 'a/b'], merge: ['nous-bot/site'], made: ['nous-bot/site'], make_default: false });
    const item = within(where).getByText('nous-bot/site').closest('li') as HTMLElement;
    expect(within(item).getByText('Made by the team')).toBeTruthy();
    expect(within(within(where).getByText('a/b').closest('li') as HTMLElement).queryByText('Made by the team')).toBeNull();
    expect(within(where).getByText(/under the relay's account once it reports it, with names it chooses\. .*The Team tab says no\./)).toBeTruthy();
    cleanup();
    // A goal without a team yet (standing access): the switch is there for when it forms one, the rest is not.
    own = goalSandbox({ allowed: true });
    render(GoalSandbox, { goal: { ref: 'G-0012', sandbox: own }, publicOnly: true, onChanged });
    expect(radio('Its team may make repositories', 'As the Team tab').checked).toBe(true);
    expect(screen.queryByText('Home network')).toBeNull();
  });

  it('shows markup of the server as text', () => {
    const where = show({ allowed: true, says: '<b>x</b>', repositories: ['a/<i>b'] });
    expect(where.querySelector('b, i')).toBeNull();
    expect(within(where).getByText('<b>x</b>')).toBeTruthy();
  });
});
