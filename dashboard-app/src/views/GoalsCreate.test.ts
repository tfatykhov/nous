import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { render, screen, fireEvent, waitFor, cleanup, within } from '@testing-library/svelte';
import { readFileSync } from 'node:fs';
import { join } from 'node:path';
import Goals from './Goals.svelte';
import { initRouter } from '../lib/router';
import { parseBlocks, styleBlocks } from '../lib/testing/css';
import { COMMANDS, LEAD, NOTES_IDENTITY, OPTIONS, PACING, goalDetail, newGoalToolsAnswer } from '../lib/testing/goalFixtures';
import { SANDBOX_WORDS } from '../lib/testing/sandboxFixtures';
import { TEAM_LIMITS } from '../lib/testing/teamsFixtures';
import { TEAM_TOOLS_NOTE, type GoalOptions } from '../lib/goals';

// F114 goals PR 2: the form that makes a draft (`#/goals/new`), over a stubbed POST /goals. Every value is made up.

type Answer = [number, unknown];
let calls: { url: string; method: string; body: unknown }[] = [];
let options: GoalOptions = OPTIONS();
let created: Answer = [201, goalDetail({ id: 'n', ref: 'G-0002', title: 'Sort the photos', state: 'draft', deadline_at: null })];
let listed: unknown[] = [];
let approve: Answer = [500, { error: 'unexpected' }];
let attach: Answer = [201, { enabled: true }];

function install() {
  vi.stubGlobal('fetch', vi.fn(async (url: string, init: RequestInit = {}) => {
    const method = init.method ?? 'GET';
    const body = typeof init.body === 'string' ? JSON.parse(init.body) : undefined;
    calls.push({ url, method, body });
    let answer: Answer = [500, { error: 'unexpected' }];
    if (method === 'GET' && url.startsWith('/goals?state=')) answer = [200, { enabled: true, goals: listed, total: listed.length }];
    else if (url === '/goals/options') answer = [200, options];
    else if (url === '/background/state') answer = [404, { error: 'not found' }];
    else if (method === 'POST' && url === '/goals') {
      answer = created;
      if (created[0] === 201) listed = [created[1]];
    } else if (method === 'GET' && url.startsWith('/goals/G-0002')) answer = [200, created[1]];
    else if (method === 'POST' && url === '/goals/G-0002/approve') answer = approve;
    else if (method === 'POST' && url === '/goals/G-0002/attachments') answer = attach;
    if (answer[0] === 0) throw new TypeError('Failed to fetch');
    if (answer[0] === -1) {
      // never answers: it ends only when its signal aborts
      return new Promise<Response>((_resolve, reject) => {
        init.signal?.addEventListener('abort', () => reject(new DOMException('The operation was aborted.', 'AbortError')));
      });
    }
    return new Response(JSON.stringify(answer[1]), { status: answer[0] });
  }));
}

const go = (hash: string) => { location.hash = hash; initRouter(); };
const posts = () => calls.filter((c) => c.method === 'POST');
async function openForm() {
  render(Goals);
  return screen.findByRole('region', { name: 'New goal' });
}
async function type(form: HTMLElement, label: string, value: string) {
  await fireEvent.input(within(form).getByLabelText(label), { target: { value } });
}
async function fillTexts(form: HTMLElement) {
  await type(form, 'Title', 'Sort the photos');
  await type(form, 'Objective', 'Put the trip photos in folders by day');
  await type(form, 'What done looks like', 'Every photo is in a folder');
}

beforeEach(() => {
  sessionStorage.clear(); // the goal last shown is remembered per browser tab
  calls = [];
  options = OPTIONS();
  listed = [];
  approve = [500, { error: 'unexpected' }];
  attach = [201, { enabled: true }];
  created = [201, goalDetail({ id: 'n', ref: 'G-0002', title: 'Sort the photos', state: 'draft', deadline_at: null })];
  install();
  go('#/goals/new');
});
afterEach(() => { cleanup(); vi.unstubAllGlobals(); });

describe('Goals: a goal with a team', () => {
  const TEAM = { off: null, limits: TEAM_LIMITS, checks_per_day: 200, check: 'check', sandbox: SANDBOX_WORDS };
  const withTeams = (over = {}) => OPTIONS({ has_default_channel: true, team: { ...TEAM, ...over } });
  const box = (form: HTMLElement) => within(form).getByRole('checkbox', { name: 'With a team' }) as HTMLInputElement;

  it.each(['auto', 'solo', 'team'])('persists the owner’s %s formation choice', async (choice) => {
    options = withTeams({ formation_available: true });
    const form = await openForm();
    const mode = within(form).getByRole('combobox', {name: 'Who should work on this goal?'}) as HTMLSelectElement;
    expect(mode.value).toBe('auto');
    await fireEvent.change(mode, {target: {value: choice}});
    await fillTexts(form);
    await fireEvent.click(within(form).getByRole('button', {name: choice === 'team' ? 'Start' : 'Create draft'}));
    await waitFor(() => expect(posts().length).toBeGreaterThan(0));
    if (choice === 'auto') expect(posts()[0].body).not.toHaveProperty('team');
    else expect(posts()[0].body).toHaveProperty('team', choice === 'team');
  });

  it('is not offered while teams are off on the server', async () => {
    const form = await openForm();
    expect(within(form).queryByRole('checkbox', { name: 'With a team' })).toBeNull();
  });

  it('cannot be ticked while none may start, and says why', async () => {
    options = withTeams({ off: 'Roles and tool lists for tasks are off, and a team needs them.' });
    go('#/goals/new?team=1');
    const form = await openForm();
    expect(box(form).disabled).toBe(true);
    expect(box(form).checked).toBe(false);
    expect(form.querySelector('.reason')!.textContent).toContain('a team needs them. So this makes a goal without a team.');
    expect(within(form).getByText('Roles and tool lists for tasks are off, and a team needs them.')).toBeTruthy();
    expect(within(form).getByRole('button', { name: 'Create draft' })).toBeTruthy();
  });

  it('shows its starting values, read-only, and where they are set', async () => {
    options = withTeams();
    const form = await openForm();
    await fireEvent.click(box(form));
    const numbers = [...form.querySelectorAll('.numbers dl > div')].map((d) => [d.querySelector('dt')!.textContent, d.querySelector('dd')!.textContent]);
    expect(numbers).toEqual([
      ['Members', '3'], ['Tasks in one session', '8'], ['Planning rounds in one session', '12'], ['Tokens in one session', '1,000,000'],
      ['Tokens of one task', '150,000'], ['Checks of briefs a day, for all teams', '200'],
    ]);
    expect(form.querySelector('.numbers a')!.getAttribute('href')).toBe('#/limits/team');
    expect(within(form).queryByText(/not started until you choose/)).toBeNull();
  });

  it('says who uses each tool only while the team is ticked, in the list and in the question', async () => {
    options = { ...withTeams(), tools: newGoalToolsAnswer() };
    const form = await openForm();
    const section = form.querySelector('[data-section="goal-tools"]') as HTMLElement;
    expect(within(section).queryByText(/In a team/)).toBeNull();
    await fireEvent.click(box(form));
    expect(within(section).getByText(TEAM_TOOLS_NOTE)).toBeTruthy();
    expect(within(section).getAllByText('In a team: a member').length).toBe(2);
    expect(within(section).getAllByText('In a team: the coordinator').length).toBe(2);
    await fireEvent.click(section.querySelector('[id="tool-c.mcp__notes__search"]') as HTMLElement);
    await fillTexts(form);
    await fireEvent.click(within(form).getByRole('button', { name: 'Start' }));
    const ask = within(form).getByRole('group', { name: 'Confirm: the tools of the new goal' });
    expect(within(ask).getByRole('listitem').textContent).toMatch(/In a team: a member\.$/);
    await fireEvent.click(box(form));
    expect(within(section).queryByText(/In a team/)).toBeNull();
    expect(within(ask).getByRole('listitem').textContent).not.toMatch(/In a team/);
  });

  it('says that members that can go online wait for the check to be chosen', async () => {
    options = withTeams({ check: 'refuse' });
    const form = await openForm();
    await fireEvent.click(box(form));
    expect(within(form).getByText(/not started until you choose how their briefs are checked/)).toBeTruthy();
  });

  it('a starting point fills what done looks like, and never over the owner\'s own words; Coding waits', async () => {
    options = withTeams();
    const form = await openForm();
    await fireEvent.click(box(form));
    const done = within(form).getByLabelText('What done looks like') as HTMLTextAreaElement;
    const point = (name: string) => form.querySelector<HTMLInputElement>(`#goal-new-point-${name}`)!;
    await fireEvent.click(point('research'));
    expect(done.value).toContain('Every claim has its source');
    await fireEvent.click(point('writing'));
    expect(done.value).toContain('One finished text');
    await type(form, 'What done looks like', 'My own words');
    await fireEvent.click(point('research'));
    expect(done.value).toBe('My own words');
    expect(point('coding').disabled).toBe(true);
    expect(within(form).getByText('Not available yet.')).toBeTruthy();
  });

  it('binds automatic delivery to the owner-selected file, future steps and chat', async () => {
    options = withTeams({delivery_available:true});
    go('#/goals/new?team=1');
    const form = await openForm();
    await fillTexts(form);
    await fireEvent.click(within(form).getByLabelText('Authorize automatic Telegram delivery'));
    await type(form, 'Configured Telegram chat ID', '-4242');
    await type(form, 'Delivery step ID', 's3');
    await type(form, 'Kept artifact path', 'tasks/2/out/kept-1-movie.mp4');
    await fireEvent.change(within(form).getByLabelText('Delivery format'), {target:{value:'video_with_audio'}});
    await type(form, 'Required step IDs (comma-separated)', 's1, s2');
    await fireEvent.click(within(form).getByRole('button', {name:'Start'}));
    await waitFor(() => expect(posts()[0]?.body).toMatchObject({delivery_rule:{
      chat_id:'-4242', step_id:'s3', artifact_path:'tasks/2/out/kept-1-movie.mp4', video:'video_with_audio', required_steps:['s1','s2'],
    }}));
  });

  it('Start makes the goal and approves it, and opens its team', async () => {
    options = withTeams();
    approve = [200, goalDetail({ id: 'n', ref: 'G-0002', state: 'active' })];
    go('#/goals/new?team=1');
    const form = await openForm();
    expect(box(form).checked).toBe(true);
    await fillTexts(form);
    expect(within(form).getByText(/Start makes the goal and approves it\. It can work in the background for up to \d+ days/)).toBeTruthy();
    await fireEvent.click(within(form).getByRole('button', { name: 'Start' }));
    await waitFor(() => expect(location.hash).toBe('#/teams/G-0002'));
    expect(posts().map((p) => p.url)).toEqual(['/goals', '/goals/G-0002/approve']);
    expect(posts()[0].body).toMatchObject({ team: true, title: 'Sort the photos' });
  });

  describe('and the sandbox', () => {
    const allow = (form: HTMLElement) => within(form).queryByRole('checkbox', { name: 'Its team may use the sandbox' }) as HTMLInputElement;
    const ticked = async (over = {}) => {
      options = withTeams(over);
      approve = [200, goalDetail({ id: 'n', ref: 'G-0002', state: 'active' })];
      go('#/goals/new?team=1');
      const form = await openForm();
      await fillTexts(form);
      return form;
    };
    const start = async (form: HTMLElement) => {
      await fireEvent.click(within(form).getByRole('button', { name: 'Start' }));
      await waitFor(() => expect(posts().length).toBe(2));
      return posts()[0].body as Record<string, unknown>;
    };

    it('is not allowed unless it is ticked, and says beside it what it means', async () => {
      const form = await ticked();
      expect(allow(form).checked).toBe(false);
      expect(within(form).getByText(SANDBOX_WORDS.says)).toBeTruthy();
      expect(within(form).queryByLabelText('Repositories (optional)')).toBeNull();
      expect('sandbox' in (await start(form))).toBe(false);
    });

    it('is sent with its home network and its repositories', async () => {
      const form = await ticked();
      await fireEvent.click(allow(form));
      const home = within(form).getByRole('checkbox', { name: 'Its commands reach the home network' }) as HTMLInputElement;
      expect(home.checked).toBe(true);
      await fireEvent.click(home);
      await type(form, 'Repositories (optional)', 'https://code.example/Owner/Name.git\n\nc/d');
      expect((await start(form)).sandbox).toEqual({ on: true, home_open: false, repositories: ['Owner/Name', 'c/d'] });
    });

    it('is offered only with a team, and only where the server has it', async () => {
      const form = await ticked();
      await fireEvent.click(allow(form));
      await fireEvent.click(box(form));
      expect(allow(form)).toBeNull();
      await fireEvent.click(within(form).getByRole('button', { name: 'Create draft' }));
      await waitFor(() => expect(posts().length).toBe(1));
      expect('sandbox' in (posts()[0].body as object)).toBe(false);
      cleanup();
      expect(allow(await ticked({ sandbox: { ...SANDBOX_WORDS, installed: false } }))).toBeNull();
    });

    it('says that its switch is off once it is ticked', async () => {
      const form = await ticked({ sandbox: { ...SANDBOX_WORDS, on: false } });
      expect(within(form).queryByText(/The sandbox is off\./)).toBeNull();
      await fireEvent.click(allow(form));
      expect(within(form).getByText(/The sandbox is off\./)).toBeTruthy();
      expect(within(form).getByRole('link', { name: 'Limits and tools, Sandbox' }).getAttribute('href')).toBe('#/limits/sandbox');
    });
  });

  it('a refused approval leaves the draft, says so, and Start is not pressed again', async () => {
    options = withTeams();
    approve = [409, { error: 'teams are off' }];
    go('#/goals/new?team=1');
    const form = await openForm();
    await fillTexts(form);
    await fireEvent.click(within(form).getByRole('button', { name: 'Start' }));
    expect(await within(form).findByText(/G-0002 was made as a draft and not started\. Teams are off\./)).toBeTruthy();
    expect(within(form).getByRole('link', { name: 'Open G-0002' }).getAttribute('href')).toBe('#/goals/g/G-0002');
    expect((await within(form).findByRole('button', { name: 'Start' }) as HTMLButtonElement).disabled).toBe(true);
    expect(location.hash).toBe('#/goals/new?team=1');
    expect(posts()).toHaveLength(2);
  });

  it('asked for while teams are off: says that this makes a goal without a team, and nothing otherwise', async () => {
    go('#/goals/new?team=1');
    const form = await openForm();
    expect(form.querySelector('.reason')!.textContent).toContain('Teams are off, so this makes a goal without a team.');
    cleanup();
    go('#/goals/new');
    expect((await openForm()).querySelector('.reason')).toBeNull();
  });

  it.each([
    ['whose answer was lost', [0, null]],
    ["that met a gateway's timeout", [504, { error: 'Gateway' }]],
    ['that met an error of the server', [500, { error: 'the request could not be processed' }]],
  ] as [string, Answer][])('an approval %s does not say that nothing was started, and takes the focus', async (_name, got) => {
    options = withTeams();
    approve = got;
    go('#/goals/new?team=1');
    const form = await openForm();
    await fillTexts(form);
    await fireEvent.click(within(form).getByRole('button', { name: 'Start' }));
    const said = await within(form).findByText(/G-0002 was made\. Whether it was started is not known\./);
    expect(form.textContent).not.toContain('not started');
    await waitFor(() => expect(document.activeElement).toBe(said));
    expect(within(form).getByRole('link', { name: 'Open G-0002' })).toBeTruthy();
  });

  it('a refused create starts nothing', async () => {
    options = withTeams();
    created = [409, { error: 'Teams are off.' }];
    go('#/goals/new?team=1');
    const form = await openForm();
    await fillTexts(form);
    await fireEvent.click(within(form).getByRole('button', { name: 'Start' }));
    expect(await within(form).findByText('Teams are off.')).toBeTruthy();
    expect(posts().map((p) => p.url)).toEqual(['/goals']);
    expect((await within(form).findByRole('button', { name: 'Start' }) as HTMLButtonElement).disabled).toBe(false);
  });

  it('cannot also run any command: that part goes, and is not sent', async () => {
    options = { ...withTeams(), commands: COMMANDS() };
    const form = await openForm();
    await fireEvent.click(form.querySelector('#goal-new-commands')!);
    await fireEvent.click(box(form));
    expect(form.querySelector('#goal-new-commands')).toBeNull();
    expect(within(form).getByText('A goal with a team cannot be allowed to run any command.')).toBeTruthy();
    await fillTexts(form);
    approve = [200, goalDetail({ id: 'n', ref: 'G-0002', state: 'active' })];
    await fireEvent.click(within(form).getByRole('button', { name: 'Start' }));
    await waitFor(() => expect(posts()).toHaveLength(2));
    expect(posts()[0].body).not.toHaveProperty('commands');
  });

  it('without the box the body says nothing about a team', async () => {
    options = withTeams();
    const form = await openForm();
    await fillTexts(form);
    await fireEvent.click(within(form).getByRole('button', { name: 'Create draft' }));
    await waitFor(() => expect(posts()).toHaveLength(1));
    expect(posts()[0].body).not.toHaveProperty('team');
  });
});

describe('Goals: the create form', () => {
  it('the presets come from the options, not from constants', async () => {
    options = OPTIONS({
      presets: {
        ...OPTIONS().presets!,
        small: { total_budget: 3_000_000, day_budget: 700_000, deadline_days: 4, sessions_per_day: 2, min_interval_seconds: 7200, jobs_per_day: 1, quiet_hours_ok: false },
      },
    });
    const form = await openForm();
    expect(within(form).getByText('3,000,000 tokens, 700,000 a day, 4 days')).toBeTruthy();
    expect(within(form).getByText('10,000,000 tokens, 2,000,000 a day, 10 days')).toBeTruthy();
    expect(within(form).getByText('Nothing runs until you approve it.')).toBeTruthy();
  });

  it('customise starts from the chosen preset and validates before sending', async () => {
    const form = await openForm();
    await fillTexts(form);
    await type(form, 'Channel', 'telegram:4242');
    await fireEvent.click(within(form).getByLabelText(/Medium/));
    await fireEvent.click(within(form).getByRole('button', { name: 'Customise the limits' }));
    const total = within(form).getByLabelText('Total budget (tokens)') as HTMLInputElement;
    await waitFor(() => expect(total.value).toBe('10000000'));
    expect(within(form).getByText('1 to 1,000,000,000', { selector: '#goal-new-total_budget-hint' })).toBeTruthy();
    await type(form, 'Day budget (tokens)', '20000000');
    await type(form, 'Sessions per day', '0');
    await fireEvent.click(within(form).getByRole('button', { name: 'Create draft' }));
    const problems = within(form).getByRole('alert');
    expect(within(problems).getByText('Sessions per day must be at least 1 and at most 24.')).toBeTruthy();
    expect(posts()).toEqual([]);
    await type(form, 'Sessions per day', '3');
    expect(within(form).getByText('The day budget cannot be larger than the total budget.')).toBeTruthy();
    await type(form, 'Day budget (tokens)', '1000000');
    await fireEvent.click(within(form).getByRole('button', { name: 'Create draft' }));
    await waitFor(() => expect(posts().length).toBe(1));
    expect(posts()[0].body).toEqual({
      title: 'Sort the photos', objective: 'Put the trip photos in folders by day', done_when: 'Every photo is in a folder',
      preset: 'custom', origin_channel: 'telegram:4242',
      limits: { total_budget: 10_000_000, day_budget: 1_000_000, deadline_days: 10, sessions_per_day: 3, min_interval_seconds: 3600, jobs_per_day: 2, quiet_hours_ok: false },
    });
  });

  it('the form requires a channel when there is no default, and not when there is', async () => {
    let form = await openForm();
    await fillTexts(form);
    await fireEvent.click(within(form).getByRole('button', { name: 'Create draft' }));
    expect(within(form).getByText('Give it a channel: this server has no default chat to ask you.')).toBeTruthy();
    expect(posts()).toEqual([]);
    cleanup();
    options = OPTIONS({ has_default_channel: true });
    form = await openForm();
    expect(within(form).getByLabelText('Channel (optional)')).toBeTruthy();
    await fillTexts(form);
    await fireEvent.click(within(form).getByRole('button', { name: 'Create draft' }));
    await waitFor(() => expect(posts().length).toBe(1));
    expect(posts()[0].body).toEqual({
      title: 'Sort the photos', objective: 'Put the trip photos in folders by day', done_when: 'Every photo is in a folder', preset: 'small',
    });
  });

  it('create posts and opens the new draft', async () => {
    const form = await openForm();
    await fillTexts(form);
    await type(form, 'Channel', 'telegram:4242');
    await fireEvent.click(within(form).getByLabelText(/Large/));
    await fireEvent.click(within(form).getByRole('button', { name: 'Create draft' }));
    await waitFor(() => expect(location.hash).toBe('#/goals/g/G-0002'));
    expect(posts()[0].body).toMatchObject({ preset: 'large' });
    expect(await screen.findByRole('region', { name: 'Sort the photos' })).toBeTruthy();
  });

  it('attaches the chosen files to the new goal before it opens, and a removed one is not sent', async () => {
    options = OPTIONS({ has_default_channel: true });
    const form = await openForm();
    await fillTexts(form);
    const input = within(form).getByLabelText('Add files') as HTMLInputElement;
    const chosen = ['mockup.png', 'old.png'].map((n) => new File([new Uint8Array([137, 80, 78, 71])], n));
    Object.defineProperty(input, 'files', { value: chosen, configurable: true });
    await fireEvent.change(input);
    await fireEvent.click(within(form).getByRole('button', { name: 'Remove old.png' }));
    await fireEvent.click(within(form).getByRole('button', { name: 'Create draft' }));
    await waitFor(() => expect(location.hash).toBe('#/goals/g/G-0002'));
    expect(posts().map((c) => c.url)).toEqual(['/goals', '/goals/G-0002/attachments']);
    expect(posts()[1].body).toEqual({ name: 'mockup.png', data_base64: 'iVBORw==' });
  });

  it('a refused file leaves the goal a draft, not started, and says which file and why', async () => {
    options = OPTIONS({ has_default_channel: true, team: { off: null, limits: TEAM_LIMITS, checks_per_day: 200, check: 'check', sandbox: SANDBOX_WORDS } });
    attach = [400, { error: 'This kind of file cannot be attached.' }];
    const form = await openForm();
    await fillTexts(form);
    await fireEvent.click(within(form).getByRole('checkbox', { name: 'With a team' }));
    const input = within(form).getByLabelText('Add files') as HTMLInputElement;
    Object.defineProperty(input, 'files', { value: [new File(['x'], 'page.html')], configurable: true });
    await fireEvent.change(input);
    await fireEvent.click(within(form).getByRole('button', { name: 'Start' }));
    const said = await within(form).findByText(/not every file was attached/);
    expect(said.textContent).toContain('G-0002 was made as a draft and not started');
    expect(said.textContent).toContain('page.html: This kind of file cannot be attached.');
    expect(posts().map((c) => c.url)).toEqual(['/goals', '/goals/G-0002/attachments']); // no approve
    expect(location.hash).toBe('#/goals/new');
  });

  it('a server refusal keeps the form filled and shows the sentence', async () => {
    created = [409, { error: "the origin channel must be <kind>:<id> of a kind the owner is sent to (telegram:<chat id>), not 'telegram:'" }];
    const form = await openForm();
    await fillTexts(form);
    await type(form, 'Channel', 'telegram:4242');
    await fireEvent.click(within(form).getByRole('button', { name: 'Create draft' }));
    expect(await within(form).findByText(/^The origin channel must be/)).toBeTruthy();
    expect((within(form).getByLabelText('Title') as HTMLInputElement).value).toBe('Sort the photos');
    expect((within(form).getByLabelText('Channel') as HTMLInputElement).value).toBe('telegram:4242');
    expect(location.hash).toBe('#/goals/new');
  });
});

describe('Goals: the create form and a lost answer', () => {
  afterEach(() => vi.useRealTimers());

  it('a create with no answer is given up after 15 s, and the form keeps what was typed', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    created = [-1, null];
    const form = await openForm();
    await fillTexts(form);
    await type(form, 'Channel', 'telegram:4242');
    await fireEvent.click(within(form).getByRole('button', { name: 'Create draft' }));
    await vi.advanceTimersByTimeAsync(16_000);
    await vi.waitFor(() => expect(within(form).getByText('No answer came back. Check the goal before trying again.')).toBeTruthy());
    expect((within(form).getByLabelText('Title') as HTMLInputElement).value).toBe('Sort the photos');
    expect((within(form).getByRole('button', { name: 'Create draft' }) as HTMLButtonElement).disabled).toBe(false);
  });
});

describe('Goals: the create form and the tools a new goal may use (F115)', () => {
  it('with the grants off there is no tools section and the body has no tools', async () => {
    const form = await openForm();
    expect(within(form).queryByText('Tools this goal may use')).toBeNull();
    await fillTexts(form);
    await type(form, 'Channel', 'telegram:4242');
    await fireEvent.click(within(form).getByRole('button', { name: 'Create draft' }));
    await waitFor(() => expect(posts().length).toBe(1));
    expect('tools' in (posts()[0].body as object)).toBe(false);
  });

  it('shows the same section after the size, asks once for the lot, then sends each chosen tool', async () => {
    options = OPTIONS({ tools: newGoalToolsAnswer() });
    const form = await openForm();
    const section = within(form).getByText('Tools this goal may use').closest('[data-section="goal-tools"]') as HTMLElement;
    expect(form.innerHTML.indexOf('goal-new-preset-small')).toBeLessThan(form.innerHTML.indexOf('data-section="goal-tools"'));
    expect(within(section).getByText(LEAD)).toBeTruthy();
    expect(within(section).getByText(/^send_file has no Telegram chat set/)).toBeTruthy();
    expect(section.querySelector('[id="tool-c.send_file"]')).toBeNull(); // a blocked tool has no box
    await fireEvent.click(section.querySelector('[id="tool-c.send_email"]') as HTMLElement);
    await fireEvent.click(section.querySelector('[id="tool-c.mcp__notes__search"]') as HTMLElement);
    await fillTexts(form);
    await type(form, 'Channel', 'telegram:4242');
    await fireEvent.click(within(form).getByRole('button', { name: 'Create draft' }));
    expect(posts()).toEqual([]);
    const ask = within(form).getByRole('group', { name: 'Confirm: the tools of the new goal' });
    expect(within(ask).getByText(/^Allow this goal to use these tools without asking you each time/)).toBeTruthy();
    expect(within(ask).getByText(/Send email, with files this goal's work wrote, to the addresses on your email allowlist/)).toBeTruthy();
    expect(within(ask).getByText(/Use search on notes \(notes\.example\.com\)/)).toBeTruthy();
    await fireEvent.click(within(ask).getByRole('button', { name: 'Yes, create' }));
    await waitFor(() => expect(posts().length).toBe(1));
    expect((posts()[0].body as { tools: unknown }).tools).toEqual([
      { tool: 'send_email', confirm: true },
      { tool: 'mcp__notes__search', confirm: true, identity: NOTES_IDENTITY },
    ]);
  });

  it('No closes the question and sends nothing; a refusal is the server sentence as sent', async () => {
    options = OPTIONS({ tools: newGoalToolsAnswer() });
    const sentence = 'send_email is switched off for background work. Set it to Allowed under Limits and tools first.';
    created = [409, { error: sentence, tool: 'send_email' }];
    const form = await openForm();
    await fireEvent.click(form.querySelector('[id="tool-c.send_email"]') as HTMLElement);
    await fillTexts(form);
    await type(form, 'Channel', 'telegram:4242');
    await fireEvent.click(within(form).getByRole('button', { name: 'Create draft' }));
    await fireEvent.click(within(form).getByRole('button', { name: 'No' }));
    expect(posts()).toEqual([]);
    await fireEvent.click(within(form).getByRole('button', { name: 'Create draft' }));
    await fireEvent.click(within(form).getByRole('button', { name: 'Yes, create' }));
    const line = await within(form).findByRole('alert');
    expect(line.textContent).toBe(sentence);
  });

  it('without a chosen tool, Create asks nothing and sends no tools', async () => {
    options = OPTIONS({ tools: newGoalToolsAnswer() });
    const form = await openForm();
    await fillTexts(form);
    await type(form, 'Channel', 'telegram:4242');
    await fireEvent.click(within(form).getByRole('button', { name: 'Create draft' }));
    await waitFor(() => expect(posts().length).toBe(1));
    expect('tools' in (posts()[0].body as object)).toBe(false);
  });
});

describe('Goals: the create form and how often a goal works (goal pacing)', () => {
  it('without pacing there is no choice and the body has no time', async () => {
    const form = await openForm();
    expect(within(form).queryByText('How often should it work?')).toBeNull();
    await fillTexts(form);
    await type(form, 'Channel', 'telegram:4242');
    await fireEvent.click(within(form).getByRole('button', { name: 'Create draft' }));
    await waitFor(() => expect(posts().length).toBe(1));
    expect('daily_at' in (posts()[0].body as object)).toBe(false);
  });

  it('with pacing: after the sizes, as often as the size allows by default, and no time sent then', async () => {
    options = OPTIONS({ pacing: PACING() });
    const form = await openForm();
    const group = within(form).getByRole('group', { name: 'How often should it work?' });
    expect(form.innerHTML.indexOf('goal-new-preset-small')).toBeLessThan(form.innerHTML.indexOf('goal-new-often'));
    expect((within(group).getByLabelText('As often as its size allows') as HTMLInputElement).checked).toBe(true);
    expect(within(group).queryByLabelText('Time of day')).toBeNull();
    await fillTexts(form);
    await type(form, 'Channel', 'telegram:4242');
    await fireEvent.click(within(form).getByRole('button', { name: 'Create draft' }));
    await waitFor(() => expect(posts().length).toBe(1));
    expect('daily_at' in (posts()[0].body as object)).toBe(false);
  });

  it('once a day starts at 09:00, names the zone, and sends the time chosen', async () => {
    options = OPTIONS({ pacing: PACING() });
    const form = await openForm();
    const group = within(form).getByRole('group', { name: 'How often should it work?' });
    await fireEvent.click(within(group).getByLabelText('Once a day'));
    const time = within(group).getByLabelText('Time of day') as HTMLInputElement;
    expect(time.value).toBe('09:00');
    // The zone in plain words beside the field; the hint under it, outside the field's column.
    const zone = within(group).getByText('New York time');
    expect(zone.parentElement?.contains(time)).toBe(true);
    const hint = within(group).getByText('It starts one session at that time each day. If you approve it after that time of day, its first session starts right away.');
    expect(hint.closest('.field')).toBeNull();
    expect(time.getAttribute('aria-describedby')).toBe(`${zone.id} ${hint.id}`);
    await fireEvent.input(time, { target: { value: '06:45' } });
    await fillTexts(form);
    await type(form, 'Channel', 'telegram:4242');
    await fireEvent.click(within(form).getByRole('button', { name: 'Create draft' }));
    await waitFor(() => expect(posts().length).toBe(1));
    expect(posts()[0].body).toMatchObject({ preset: 'small', daily_at: '06:45' });
  });

  it('an empty time is said before anything is sent', async () => {
    options = OPTIONS({ pacing: PACING() });
    const form = await openForm();
    await fireEvent.click(within(form).getByLabelText('Once a day'));
    await fireEvent.input(within(form).getByLabelText('Time of day'), { target: { value: '' } });
    await fillTexts(form);
    await type(form, 'Channel', 'telegram:4242');
    await fireEvent.click(within(form).getByRole('button', { name: 'Create draft' }));
    expect(within(within(form).getByRole('alert')).getByText('Type the time of day as HH:MM, from 00:00 to 23:59.')).toBeTruthy();
    expect(posts()).toEqual([]);
  });
});

describe('Goals: the create form, once a day, the review follow-ups', () => {
  it('custom limits keep sessions per day but do not let it be typed for a once-a-day goal, and say why', async () => {
    options = OPTIONS({ pacing: PACING() });
    const form = await openForm();
    await fireEvent.click(within(form).getByRole('button', { name: 'Customise the limits' }));
    const perDay = within(form).getByLabelText('Sessions per day') as HTMLInputElement;
    expect(perDay.disabled).toBe(false);
    await fireEvent.click(within(form).getByLabelText('Once a day'));
    expect(perDay.disabled).toBe(true);
    expect(within(form).getByText('Sessions per day does not apply: a goal that works once a day starts one session a day.')).toBeTruthy();
    await fireEvent.click(within(form).getByLabelText('As often as its size allows'));
    expect(perDay.disabled).toBe(false);
  });

  it('a field that does not apply looks disabled, as disabled fields do elsewhere', () => {
    const css = parseBlocks(styleBlocks(readFileSync(join(__dirname, 'goals/NewGoal.svelte'), 'utf-8')));
    expect(css.get('.field input:disabled')).toMatchObject({ opacity: '0.6' });
  });
});

describe('Goals: the create form, the gap between sessions in minutes', () => {
  it('shows the gap in minutes with its range in minutes, and sends it in seconds', async () => {
    const form = await openForm();
    await fillTexts(form);
    await type(form, 'Channel', 'telegram:4242');
    await fireEvent.click(within(form).getByRole('button', { name: 'Customise the limits' }));
    const gap = within(form).getByLabelText('Shortest gap between sessions (minutes)') as HTMLInputElement;
    expect(gap.value).toBe('120'); // the small size's 7,200 seconds
    expect(document.getElementById('goal-new-min_interval_seconds-hint')?.textContent).toBe('1 to 10,080');
    await type(form, 'Shortest gap between sessions (minutes)', '0');
    await fireEvent.click(within(form).getByRole('button', { name: 'Create draft' }));
    expect(within(within(form).getByRole('alert')).getByText('The shortest gap between sessions must be at least 1 and at most 10,080 minutes.')).toBeTruthy();
    expect(posts()).toEqual([]);
    await type(form, 'Shortest gap between sessions (minutes)', '45');
    await fireEvent.click(within(form).getByRole('button', { name: 'Create draft' }));
    await waitFor(() => expect(posts().length).toBe(1));
    expect((posts()[0].body as { limits: { min_interval_seconds: number } }).limits.min_interval_seconds).toBe(2700);
  });
});
