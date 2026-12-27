import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { render, screen, fireEvent, waitFor, cleanup, within } from '@testing-library/svelte';
import Goals from './Goals.svelte';
import { initRouter } from '../lib/router';
import { COMMANDS, COMMANDS_ON, DESCRIPTION, NOW, OPTIONS, activityAnswer, goalDetail, goalRow } from '../lib/testing/goalFixtures';
import { commandsMostHoursLeft, commandsProblem, commandsSentence, confirmText, type GoalDetail, type GoalOptions } from '../lib/goals';

// A goal that may run any command, on the Goals screen: the create form's part only when the server sends it, the
// sentence from the server's template typed before Create can be pressed, the body POST /goals takes, the
// goal page's card in the server's words with Return to contained (no question first), the approve question that
// names the hours, and Allow commands on a goal that exists (its form, the body it sends, the server's reason where the
// goal cannot be allowed). Every value is made up.

type Answer = [number, unknown];
type Call = { url: string; method: string; body: unknown };
let calls: Call[] = [];
let options: GoalOptions = OPTIONS({ commands: COMMANDS() });
let details: Record<string, GoalDetail> = {};
let created: Answer = [201, {}];
let contained: Answer = [200, {}];
let allowed: Answer = [200, {}];

function rowOf(d: GoalDetail) {
  const keys = Object.keys(goalRow()) as (keyof ReturnType<typeof goalRow>)[];
  return Object.fromEntries(keys.map((k) => [k, d[k]]));
}

function install() {
  vi.stubGlobal('fetch', vi.fn(async (url: string, init: RequestInit = {}) => {
    const method = init.method ?? 'GET';
    const body = typeof init.body === 'string' && init.body ? JSON.parse(init.body) : undefined;
    calls.push({ url, method, body });
    const path = url.split('?')[0];
    const ref = decodeURIComponent(path.split('/')[2] ?? '');
    let answer: Answer = [500, { error: `unexpected ${method} ${url}` }];
    if (method === 'GET' && path === '/goals') answer = [200, { enabled: true, goals: Object.values(details).map(rowOf), total: Object.keys(details).length }];
    else if (path === '/goals/options') answer = [200, options];
    else if (path === '/background/state') answer = [404, { error: 'not found' }];
    else if (method === 'POST' && path === '/goals') answer = created;
    else if (method === 'POST' && path.endsWith('/contained')) answer = contained;
    else if (method === 'POST' && path.endsWith('/commands')) answer = allowed;
    else if (method === 'GET' && path.endsWith('/activity')) answer = [200, activityAnswer()];
    else if (method === 'GET' && path.split('/').length === 3 && ref in details) answer = [200, details[ref]];
    else if (method === 'GET' && path.endsWith('/tools')) answer = [200, { enabled: true, grants_enabled: false }];
    return new Response(JSON.stringify(answer[1]), { status: answer[0] });
  }));
}

const go = (hash: string) => { location.hash = hash; initRouter(); };
const posts = () => calls.filter((c) => c.method === 'POST');

beforeEach(() => {
  sessionStorage.clear();
  calls = [];
  options = OPTIONS({ commands: COMMANDS() });
  details = {};
  created = [201, goalDetail({ id: 'n', ref: 'G-0002', title: 'Ship the fix', state: 'draft', deadline_at: null })];
  contained = [200, {}];
  allowed = [200, {}];
  install();
});
afterEach(() => { cleanup(); vi.unstubAllGlobals(); });

async function openForm() {
  go('#/goals/new');
  render(Goals);
  return screen.findByRole('region', { name: 'New goal' });
}

async function fill(form: HTMLElement) {
  await fireEvent.input(within(form).getByLabelText('Title'), { target: { value: 'Ship the fix' } });
  await fireEvent.input(within(form).getByLabelText('Objective'), { target: { value: 'Push the fix to a branch' } });
  await fireEvent.input(within(form).getByLabelText('What done looks like'), { target: { value: 'Pushed' } });
  await fireEvent.input(within(form).getByLabelText('Channel'), { target: { value: 'telegram:4242' } });
}

describe('the create form', () => {
  it('has no part for running any command when the server sends none', async () => {
    options = OPTIONS();
    const form = await openForm();
    expect(within(form).queryByText(COMMANDS().words.checkbox)).toBeNull();
    expect(form.textContent).not.toContain('run any command');
    expect(form.querySelector('#goal-new-commands')).toBeNull();
    expect(within(form).queryAllByRole('checkbox')).toHaveLength(0);
  });

  it('shows the server words, the sentence from its template, and keeps Create off until it is typed', async () => {
    const form = await openForm();
    await fill(form);
    const submit = within(form).getByRole('button', { name: 'Create draft' }) as HTMLButtonElement;
    expect(submit.disabled).toBe(false);
    await fireEvent.click(within(form).getByRole('checkbox', { name: COMMANDS().words.checkbox }));
    expect(within(form).getByText(DESCRIPTION)).toBeTruthy();
    expect((within(form).getByLabelText('Hours from approval') as HTMLInputElement).value).toBe('24');
    expect(within(form).getByText('allow this goal to run any command for 24 hours')).toBeTruthy();
    expect(within(form).getByText('1 to 24')).toBeTruthy();
    expect(submit.disabled).toBe(true);
    const typed = within(form).getByLabelText('Type this sentence to allow it');
    await fireEvent.input(typed, { target: { value: 'Allow this goal to run any command for 24 hours' } });
    expect(submit.disabled).toBe(true); // the case counts
    await fireEvent.input(within(form).getByLabelText('Hours from approval'), { target: { value: '1' } });
    expect(within(form).getByText('allow this goal to run any command for 1 hour')).toBeTruthy();
    await fireEvent.input(typed, { target: { value: 'allow this goal to run any command for 1 hour' } });
    expect(submit.disabled).toBe(false);
    await fireEvent.click(submit);
    await waitFor(() => expect(posts()).toHaveLength(1));
    expect(posts()[0].body).toEqual({
      title: 'Ship the fix',
      objective: 'Push the fix to a branch',
      done_when: 'Pushed',
      preset: 'small',
      origin_channel: 'telegram:4242',
      commands: { hours: 1, confirm: 'allow this goal to run any command for 1 hour' },
    });
  });

  it('bounds the hours by the goal deadline and by the server ceiling, in the server words', async () => {
    const refusals = { hours_range: 'From 1 to {n} hours here.', confirm: 'The sentence differs.' };
    options = OPTIONS({ commands: COMMANDS({ max_hours: 2160, refusals }) });
    const form = await openForm();
    await fireEvent.click(within(form).getByRole('checkbox', { name: COMMANDS().words.checkbox }));
    expect(within(form).getByText('1 to 72')).toBeTruthy(); // small: 3 days
    expect(within(form).getByText('The sentence differs.')).toBeTruthy();
    await fireEvent.input(within(form).getByLabelText('Hours from approval'), { target: { value: '73' } });
    expect(within(form).getByText('From 1 to 72 hours here.')).toBeTruthy();
  });

  it('leaves the part out of the body when it is not chosen', async () => {
    const form = await openForm();
    await fill(form);
    await fireEvent.click(within(form).getByRole('button', { name: 'Create draft' }));
    await waitFor(() => expect(posts()).toHaveLength(1));
    expect(posts()[0].body).not.toHaveProperty('commands');
  });

  it('shows a refusal in the server words', async () => {
    created = [409, { error: 'Another goal may run any command already. Only one can at a time.' }];
    const form = await openForm();
    await fill(form);
    await fireEvent.click(within(form).getByRole('checkbox', { name: COMMANDS().words.checkbox }));
    await fireEvent.input(within(form).getByLabelText('Type this sentence to allow it'), {
      target: { value: 'allow this goal to run any command for 24 hours' },
    });
    await fireEvent.click(within(form).getByRole('button', { name: 'Create draft' }));
    expect(await within(form).findByText('Another goal may run any command already. Only one can at a time.')).toBeTruthy();
  });

  it('builds the sentence exactly as the server does', () => {
    const words = COMMANDS();
    expect(commandsSentence(words, 1)).toBe('allow this goal to run any command for 1 hour');
    expect(commandsSentence(words, 24)).toBe('allow this goal to run any command for 24 hours');
  });
});

describe('the goal page', () => {
  const show = async (goal: GoalDetail) => {
    details = { [goal.ref]: goal };
    go(`#/goals/${goal.ref}`);
    render(Goals);
    return screen.findByRole('heading', { name: goal.title });
  };

  it('a contained goal on a server with the mode off has no card', async () => {
    options = OPTIONS();
    await show(goalDetail({ ref: 'G-0001' }));
    expect(screen.queryByRole('heading', { name: 'May run any command' })).toBeNull();
    expect(screen.getByText('Contained')).toBeTruthy();
  });

  it('a goal in the mode shows the server words and a Return to contained that asks nothing', async () => {
    const goal = goalDetail({
      ref: 'G-0003', title: 'Ship the fix', mode: 'commands', mode_hours: 8, mode_until: '2026-11-15T20:00:00+00:00',
      commands: COMMANDS_ON, actions: ['pause', 'stop', 'note', 'cancel', 'contained'],
    });
    await show(goal);
    const card = screen.getByRole('heading', { name: 'May run any command' }).closest('.card') as HTMLElement;
    expect(within(card).getByText('On until 2026-11-15 20:00 UTC.')).toBeTruthy();
    expect(within(card).getByText(DESCRIPTION)).toBeTruthy();
    expect(within(card).getByText(COMMANDS().words.stops)).toBeTruthy();
    expect(within(card).getByText(`${COMMANDS().words.return_note} ${COMMANDS().words.return_stop}`)).toBeTruthy();
    // Not among the other actions.
    const head = screen.getByRole('heading', { name: 'Ship the fix' }).closest('.card') as HTMLElement;
    expect(within(head).queryByRole('button', { name: 'Return to contained' })).toBeNull();
    contained = [200, { ...goal, mode: 'contained', mode_hours: null, mode_until: null, actions: ['pause', 'stop', 'note', 'cancel'],
      commands: { state: 'ended', says: 'Ended: Returned to contained.', usable: false, not_usable_why: null, approve: null, allow_blocked: null } }];
    details[goal.ref] = contained[1] as GoalDetail;
    await fireEvent.click(within(card).getByRole('button', { name: 'Return to contained' }));
    await waitFor(() => expect(posts()).toHaveLength(1));
    expect(posts()[0].url).toBe('/goals/G-0003/contained');
    expect(posts()[0].body).toBeUndefined();
    expect(await screen.findByText('Ended: Returned to contained.')).toBeTruthy();
    expect(await screen.findByText('Returned to contained.')).toBeTruthy();
  });

  it('says why the tasks do not run any command now', async () => {
    await show(goalDetail({
      ref: 'G-0004', title: 'Held', mode: 'commands', mode_hours: 8, mode_until: '2026-11-15T20:00:00+00:00',
      commands: { ...COMMANDS_ON, usable: false, not_usable_why: 'bash is locked by the server.' },
      actions: ['contained'],
    }));
    expect(screen.getByText('bash is locked by the server.')).toBeTruthy();
  });

  it('an armed draft says it is set, and the approve question names the hours', async () => {
    const goal = goalDetail({
      ref: 'G-0005', title: 'Armed', state: 'draft', deadline_at: null, approved_at: null, mode: 'commands', mode_hours: 5,
      commands: {
        state: 'set', says: 'Set: 5 hours from approval.', usable: false,
        not_usable_why: 'The goal is a draft: its time starts when you approve it.',
        approve: "Approving starts its time: this goal's tasks may then run any command for 5 hours.",
        allow_blocked: null,
      },
      actions: ['approve', 'budget', 'deadline', 'note', 'cancel', 'contained'],
    });
    await show(goal);
    expect(screen.getByText('Set: 5 hours from approval.')).toBeTruthy();
    await fireEvent.click(screen.getByRole('button', { name: 'Approve' }));
    expect(await screen.findByText(confirmText('approve', goal, { driverRunning: false }))).toBeTruthy();
    expect(confirmText('approve', goal, { driverRunning: false })).toContain("this goal's tasks may then run any command for 5 hours.");
  });

  it('a goal without Stop now (an armed draft) has the note under Return to contained without naming Stop now', async () => {
    const { return_note: note, return_stop: stop } = COMMANDS().words;
    expect(stop).toBe('Use Stop now for the session.');
    await show(goalDetail({
      ref: 'G-0007', title: 'Armed draft', state: 'draft', deadline_at: null, approved_at: null, mode: 'commands',
      mode_hours: 5, actions: ['approve', 'note', 'cancel', 'contained'],
      commands: { state: 'set', says: 'Set: 5 hours from approval.', usable: false, not_usable_why: null, approve: null, allow_blocked: null },
    }));
    const shown = screen.getByText(note);
    expect(shown.textContent).toBe(note);
    expect(screen.queryByText(stop, { exact: false })).toBeNull();
    expect(screen.getByRole('button', { name: 'Return to contained' }).getAttribute('aria-describedby')).toBe(shown.id);
  });

  it('a goal where Stop now is offered names it after the note', async () => {
    const { return_note: note, return_stop: stop } = COMMANDS().words;
    await show(goalDetail({
      ref: 'G-0008', title: 'Running', mode: 'commands', mode_hours: 8, mode_until: '2026-11-15T20:00:00+00:00',
      commands: COMMANDS_ON, actions: ['pause', 'stop', 'note', 'cancel', 'contained'],
    }));
    const shown = screen.getByText(`${note} ${stop}`);
    expect(screen.getByRole('button', { name: 'Return to contained' }).getAttribute('aria-describedby')).toBe(shown.id);
  });

  it('an ended mode says why, with the server words', async () => {
    await show(goalDetail({
      ref: 'G-0006', title: 'Ended',
      commands: { state: 'ended', says: 'Ended: Its end time passed.', usable: false, not_usable_why: null, approve: null, allow_blocked: null },
    }));
    expect(screen.getByText('Ended: Its end time passed.')).toBeTruthy();
    expect(screen.queryByRole('button', { name: 'Return to contained' })).toBeNull();
  });
});

describe('Allow commands on a goal that exists', () => {
  const SENTENCE = 'allow this goal to run any command for 5 hours';
  const OFF = { state: 'off' as const, says: 'Off', usable: false, not_usable_why: null, approve: null, allow_blocked: null };
  /** A contained goal the server offers it for; its deadline far enough off for the server's 24 hours. */
  const plain = (over: Partial<GoalDetail> = {}) => goalDetail({
    ref: 'G-0003', title: 'Ship the fix', deadline_at: new Date(Date.now() + 10 * 86_400_000).toISOString(),
    commands: OFF, actions: ['pause', 'stop', 'note', 'cancel', 'commands'], ...over,
  });
  const show = async (goal: GoalDetail) => {
    details = { [goal.ref]: goal };
    go(`#/goals/${goal.ref}`);
    render(Goals);
    await screen.findByRole('heading', { name: goal.title });
  };
  const open = async () => {
    await fireEvent.click(await screen.findByRole('button', { name: 'Allow commands' }));
    return screen.findByRole('form', { name: 'Confirm: Allow commands' });
  };
  const type = (form: HTMLElement, label: string, value: string) =>
    fireEvent.input(within(form).getByLabelText(label), { target: { value } });

  it('prefills a chat draft and sends the choices shown on approval', async () => {
    options.server = {
      available: true, reason: null, keys: ['paint'], companies: ['Claude'], team: ['Claude'], reader: true,
      rules: 'Rules', keys_note: 'Keys', money: 'Spend', memory: 'Memory', providers: 'Companies', stop: 'Stop',
    };
    const server = { keys: ['paint'], needed: ['ink'], cents: 300, memories: false, companies: [] };
    const goal = plain({ state: 'draft', approved_at: null, deadline_at: null, actions: ['approve'],
      chat_choices: { team: true, sandbox: true, internet: 'open', server }, updated_at: new Date(NOW).toISOString() });
    await show(goal);
    await fireEvent.click(screen.getByRole('button', { name: 'Approve' }));
    expect((screen.getByLabelText('paint') as HTMLInputElement).checked).toBe(true);
    expect((screen.getByLabelText(/Still needed/) as HTMLInputElement).value).toBe('ink');
    await fireEvent.click(screen.getByLabelText('Allow internet in the sandbox'));
    await fireEvent.click(screen.getByLabelText('Read private memories'));
    expect((screen.getByLabelText('Claude') as HTMLInputElement).checked).toBe(true);
    await fireEvent.click(screen.getByRole('button', { name: 'Yes, approve' }));
    await waitFor(() => expect(posts()).toHaveLength(1));
    expect(posts()[0].body).toEqual({ revision: goal.updated_at,
      chat_choices: { team: true, sandbox: true, internet: 'off' },
      server: { ...server, memories: true, companies: ['Claude'] } });
  });

  it('offers named destinations unchecked and starts with only the chosen recipient', async () => {
    const goal = plain({ state: 'draft', approved_at: null, deadline_at: null, actions: ['approve'],
      objective: 'Publish to demo.example.org and send to help@example.org',
      updated_at: new Date(NOW).toISOString() });
    await show(goal);
    await fireEvent.click(screen.getByRole('button', { name: 'Approve' }));
    expect((screen.getByLabelText('Publish to demo.example.org') as HTMLInputElement).checked).toBe(false);
    const address = screen.getByLabelText('Send to help@example.org') as HTMLInputElement;
    expect(address.checked).toBe(false);
    await fireEvent.click(address);
    await fireEvent.click(screen.getByRole('button', { name: 'Yes, approve' }));
    await waitFor(() => expect(posts()).toHaveLength(1));
    expect(posts()[0].body).toEqual({revision: goal.updated_at, targets: [{action: 'send', where: 'help@example.org'}]});
  });

  it('keeps timed commands when the command account is unavailable', async () => {
    options.server = {
      available: false, reason: 'Separate account needed', keys: [], companies: [], reader: false,
      rules: '', keys_note: '', money: '', memory: '', providers: '', stop: '',
    };
    await show(plain());
    expect(await open()).toBeTruthy();
  });

  it('shows the conditions and submits only the selected server access with the current revision', async () => {
    options.server = {
      available: true, reason: null, keys: ['paint', 'paper'], companies: ['Claude'], reader: true,
      rules: 'Rules for programs', keys_note: 'Programs can open other files', money: 'Limit the key at the provider',
      memory: 'Programs can read memories and go online', providers: 'Model companies', stop: 'Detached work may continue',
    };
    const goal = plain({ updated_at: new Date(NOW).toISOString() });
    await show(goal);
    expect(screen.queryByText('Allow server work')).toBeNull();
    await fireEvent.click(screen.getByLabelText(/Run programs on the server/));
    expect(screen.getByText(options.server.money)).toBeTruthy();
    await fireEvent.click(screen.getByLabelText('paint'));
    await fireEvent.input(screen.getByLabelText(/Outside spending for/), {target: {value:'2.01'}});
    await fireEvent.click(screen.getByLabelText('Read private memories'));
    const allow = screen.getByRole('button', { name: 'Allow server work' }) as HTMLButtonElement;
    expect(allow.disabled).toBe(true);
    await fireEvent.click(screen.getByLabelText('Claude'));
    await fireEvent.click(allow);
    await waitFor(() => expect(posts()).toHaveLength(1));
    expect(posts()[0].body).toEqual({
      server: { keys: ['paint'], needed: [], cents: 201, companies: ['Claude'], memories: true }, revision: goal.updated_at,
    });
  });

  it('is shown once, with the mode and not among the other actions, only where the server offers it', async () => {
    await show(plain());
    const card = screen.getByRole('heading', { name: 'May run any command' }).closest('.card') as HTMLElement;
    expect(within(card).getByRole('button', { name: 'Allow commands' })).toBeTruthy();
    expect(screen.getAllByRole('button', { name: 'Allow commands' })).toHaveLength(1);
    cleanup();
    await show(plain({ actions: ['pause', 'stop', 'note', 'cancel'] }));
    expect(screen.queryByRole('button', { name: 'Allow commands' })).toBeNull();
    cleanup();
    options = OPTIONS(); // the server without the mode sends no words: nothing is shown
    await show(plain());
    expect(screen.queryByRole('button', { name: 'Allow commands' })).toBeNull();
  });

  it('takes the hours and the sentence for those hours, and sends both', async () => {
    const goal = plain();
    await show(goal);
    const form = await open();
    expect(posts()).toHaveLength(0);
    expect(within(form).getByText(DESCRIPTION)).toBeTruthy();
    const yes = within(form).getByRole('button', { name: 'Yes, allow it' }) as HTMLButtonElement;
    expect((within(form).getByLabelText('Hours from now') as HTMLInputElement).value).toBe('24');
    expect(document.activeElement).toBe(within(form).getByLabelText('Hours from now'));
    expect(within(form).getByText('1 to 24')).toBeTruthy();
    expect(yes.disabled).toBe(true);
    await type(form, 'Hours from now', '5');
    expect(within(form).getByText(SENTENCE)).toBeTruthy();
    await type(form, 'Type this sentence to allow it', SENTENCE.toUpperCase());
    expect(yes.disabled).toBe(true);
    await type(form, 'Type this sentence to allow it', SENTENCE);
    expect(yes.disabled).toBe(false);
    await type(form, 'Hours from now', '6'); // the sentence is the one for other hours
    expect(yes.disabled).toBe(true);
    await type(form, 'Hours from now', '5');
    allowed = [200, { ...goal, mode: 'commands', mode_hours: 5, mode_until: '2026-11-15T20:00:00+00:00', commands: COMMANDS_ON,
      actions: ['pause', 'stop', 'note', 'cancel', 'contained'] }];
    details[goal.ref] = allowed[1] as GoalDetail;
    await fireEvent.click(yes);
    await waitFor(() => expect(posts()).toHaveLength(1));
    expect(posts()[0]).toEqual({ url: '/goals/G-0003/commands', method: 'POST', body: { hours: 5, confirm: SENTENCE } });
    expect(await screen.findByText('On until 2026-11-15 20:00 UTC.')).toBeTruthy();
    const card = screen.getByRole('heading', { name: 'May run any command' }).closest('.card') as HTMLElement;
    expect(await within(card).findByText('Allowed.')).toBeTruthy();
    expect(screen.queryByRole('form', { name: 'Confirm: Allow commands' })).toBeNull();
  });

  it('says when its time starts: a draft from approval, an active goal now and its session too, a paused goal now', async () => {
    const { allow_draft: draft, allow_live: live, allow_session: session } = COMMANDS().words;
    await show(plain({ state: 'draft', deadline_at: null, approved_at: null, deadline_days: 1 }));
    let form = await open();
    expect(within(form).getByLabelText('Hours from approval')).toBeTruthy();
    expect(within(form).queryByLabelText('Hours from now')).toBeNull();
    expect(within(form).getByText(draft)).toBeTruthy();
    expect(form.textContent).not.toContain(session);
    cleanup();
    await show(plain());
    form = await open();
    expect(within(form).queryByLabelText('Hours from approval')).toBeNull();
    expect(within(form).getByText(`${live} ${session}`)).toBeTruthy();
    cleanup();
    await show(plain({ state: 'paused', pause_reason: 'owner' }));
    form = await open();
    expect(within(form).getByLabelText('Hours from now')).toBeTruthy();
    expect(within(form).getByText(live).textContent).not.toContain(session);
  });

  it('No and Escape close the form with nothing sent', async () => {
    await show(plain());
    const form = await open();
    await fireEvent.click(within(form).getByRole('button', { name: 'No' }));
    expect(screen.queryByRole('form', { name: 'Confirm: Allow commands' })).toBeNull();
    expect(document.activeElement).toBe(screen.getByRole('button', { name: 'Allow commands' }));
    await open();
    await fireEvent.keyDown(window, { key: 'Escape' });
    await waitFor(() => expect(screen.queryByRole('form', { name: 'Confirm: Allow commands' })).toBeNull());
    expect(posts()).toHaveLength(0);
  });

  it('shows a refusal in the server words, with the mode', async () => {
    allowed = [409, { error: 'Another goal may run any command already. Only one can at a time.' }];
    await show(plain());
    const form = await open();
    await type(form, 'Hours from now', '5');
    await type(form, 'Type this sentence to allow it', SENTENCE);
    await fireEvent.click(within(form).getByRole('button', { name: 'Yes, allow it' }));
    const refusal = await screen.findByText('Another goal may run any command already. Only one can at a time.');
    const card = screen.getByRole('heading', { name: 'May run any command' }).closest('.card') as HTMLElement;
    expect(card.contains(refusal)).toBe(true);
  });

  const refused = async (after: GoalDetail) => {
    await show(plain());
    const form = await open();
    await type(form, 'Hours from now', '5');
    await type(form, 'Type this sentence to allow it', SENTENCE);
    details['G-0003'] = after;
    await fireEvent.click(within(form).getByRole('button', { name: 'Yes, allow it' }));
    await waitFor(() => expect(posts()).toHaveLength(1));
    await waitFor(() => expect((within(form).getByLabelText('Hours from now') as HTMLInputElement).disabled).toBe(false));
    expect((within(form).getByLabelText('Hours from now') as HTMLInputElement).value).toBe('5');
    expect((within(form).getByLabelText('Type this sentence to allow it') as HTMLInputElement).value).toBe(SENTENCE);
    return form;
  };
  const yesOf = (form: HTMLElement) => within(form).getByRole('button', { name: 'Yes, allow it' }) as HTMLButtonElement;

  it('keeps the form open after a refusal, with what was typed and the refusal in it, ready to send again', async () => {
    allowed = [409, { error: 'The goal changed meanwhile; nothing was done.' }];
    const form = await refused(plain());
    expect(within(form).getByText('The goal changed meanwhile; nothing was done.')).toBeTruthy();
    await waitFor(() => expect(document.activeElement).toBe(within(form).getByLabelText('Type this sentence to allow it')));
    expect(yesOf(form).disabled).toBe(false);
    allowed = [200, {}];
    details['G-0003'] = plain({ mode: 'commands', mode_hours: 5, commands: COMMANDS_ON, actions: ['stop', 'contained'] });
    await fireEvent.click(yesOf(form));
    await waitFor(() => expect(posts()).toHaveLength(2));
    expect(await screen.findByText('Allowed.')).toBeTruthy();
    expect(screen.queryByRole('form', { name: 'Confirm: Allow commands' })).toBeNull();
  });

  it('keeps it open where the refusal means the goal cannot be allowed now: the reason once, the button off', async () => {
    const why = 'Another goal may run any command already. Only one can at a time.';
    allowed = [409, { error: why }];
    const form = await refused(plain({ actions: ['stop'], commands: { ...OFF, allow_blocked: why } }));
    expect(screen.getAllByText(why)).toHaveLength(1);
    expect(yesOf(form).disabled).toBe(true);
    await fireEvent.submit(form); // Enter in a field
    expect(posts()).toHaveLength(1);
    // The other goal has ended: what was typed can be sent.
    details['G-0003'] = plain();
    await fireEvent.click(screen.getByRole('button', { name: 'Refresh' }));
    await waitFor(() => expect(yesOf(form).disabled).toBe(false));
  });

  it('closes for good once the goal is in the mode: it does not open again when the goal returns to contained', async () => {
    await show(plain());
    await open();
    details['G-0003'] = plain({ mode: 'commands', mode_hours: 5, commands: COMMANDS_ON, actions: ['stop', 'contained'] });
    await fireEvent.click(screen.getByRole('button', { name: 'Refresh' }));
    await waitFor(() => expect(screen.queryByRole('form', { name: 'Confirm: Allow commands' })).toBeNull());
    details['G-0003'] = plain();
    await fireEvent.click(screen.getByRole('button', { name: 'Refresh' }));
    await screen.findByRole('button', { name: 'Allow commands' });
    expect(screen.queryByRole('form', { name: 'Confirm: Allow commands' })).toBeNull();
  });

  it('sends on Enter only what the button would, and says what is wrong with the hours beside them', async () => {
    await show(plain());
    const form = await open();
    await fireEvent.submit(form);
    expect(posts()).toHaveLength(0);
    await type(form, 'Hours from now', '48');
    const hours = within(form).getByLabelText('Hours from now');
    expect(within(form).getByText('Hours must be a whole number from 1 to 24.')).toBeTruthy();
    expect(hours.getAttribute('aria-invalid')).toBe('true');
    expect(within(form).queryByText(/^allow this goal/)).toBeNull(); // no sentence for hours that cannot be sent
    await type(form, 'Hours from now', '5');
    await type(form, 'Type this sentence to allow it', SENTENCE);
    await fireEvent.submit(form);
    await waitFor(() => expect(posts()).toHaveLength(1));
    expect(posts()[0].body).toEqual({ hours: 5, confirm: SENTENCE });
  });

  it('says why a goal cannot be allowed now, in place of the button', async () => {
    const why = 'Another goal may run any command already. Only one can at a time.';
    await show(plain({ actions: ['pause', 'stop', 'note', 'cancel'], commands: { ...OFF, allow_blocked: why } }));
    const card = screen.getByRole('heading', { name: 'May run any command' }).closest('.card') as HTMLElement;
    expect(within(card).getByText(why)).toBeTruthy();
    expect(screen.queryByRole('button', { name: 'Allow commands' })).toBeNull();
  });

  it('on the folding page a contained goal keeps its one line, with the button, the form and the reason there', async () => {
    options = OPTIONS({ commands: COMMANDS(), activity: true });
    await show(plain());
    const line = (await screen.findByText('May run any command: Off')).closest('.mode-line') as HTMLElement;
    expect(screen.queryByRole('heading', { name: 'May run any command' })).toBeNull();
    expect(within(line).getByRole('button', { name: 'Allow commands' })).toBeTruthy();
    expect(line.contains(await open())).toBe(true);
    cleanup();
    await show(plain({ actions: ['note'], commands: { ...OFF, allow_blocked: 'Less than an hour is left.' } }));
    const reason = await screen.findByText('Less than an hour is left.');
    expect(reason.closest('.mode-line')).not.toBeNull();
  });

  it('bounds the hours as the server does', () => {
    const words = COMMANDS();
    const at = (hours: number) => ({ state: 'active' as const, deadline_days: 3, deadline_at: new Date(NOW + hours * 3_600_000).toISOString() });
    expect(commandsMostHoursLeft(words, at(5.5), NOW)).toBe(5);
    expect(commandsMostHoursLeft(words, at(100), NOW)).toBe(24);
    expect(commandsMostHoursLeft(words, at(0.9), NOW)).toBe(0);
    expect(commandsMostHoursLeft(words, at(-2), NOW)).toBe(0);
    expect(commandsMostHoursLeft(COMMANDS({ max_hours: 2160 }), { state: 'draft', deadline_days: 3, deadline_at: null }, NOW)).toBe(72);
    expect(commandsProblem(words, 6, commandsSentence(words, 6), 5)).toBe('Hours must be a whole number from 1 to 5.');
    expect(commandsProblem(words, 5, ` ${SENTENCE} `, 5)).toBeNull();
    expect(commandsProblem(words, 5, 'yes', 5)).toBe(words.refusals.confirm);
  });
});
