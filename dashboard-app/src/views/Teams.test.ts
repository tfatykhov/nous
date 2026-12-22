import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/svelte';
import { readFileSync } from 'node:fs';
import { join } from 'node:path';
import Teams from './Teams.svelte';
import Goals from './Goals.svelte';
import { initRouter } from '../lib/router';
import { markupOf, parseBlocks, styleBlocks } from '../lib/testing/css';
import { OPTIONS, awaitingProposal, goalDetail } from '../lib/testing/goalFixtures';
import {
  ASK, MESSAGES, OTHER_TEAMS, TASKS, TEAM_LIMITS, TEAM_NOW, endedAnswer, notStartedAnswer, teamAnswer, teamList, teamRow, teamTask,
} from '../lib/testing/teamsFixtures';
import type { GoalDetail } from '../lib/goals';
import type { TeamAnswer, TeamList } from '../lib/teams';

// F124: the Teams screen over GET /teams, GET /goals/{ref}/team and the goals' own routes. The fixtures have the shapes
// the server sends (tests/test_goal_teams_screen.py); every value is made up.

type Answer = [number, unknown];
let calls: { method: string; url: string; body: unknown }[] = [];
let list: TeamList;
let answer: TeamAnswer;
let detail: GoalDetail;
let handlers: Record<string, (body: unknown) => Answer> = {};

const goal = (over: Partial<GoalDetail> = {}) =>
  goalDetail({ ...teamRow(), team_limits: TEAM_LIMITS, actions: ['pause', 'stop', 'budget', 'deadline', 'note', 'cancel'], ...over });

beforeEach(() => {
  sessionStorage.clear();
  calls = [];
  handlers = {};
  list = teamList();
  answer = teamAnswer();
  detail = goal();
  vi.useFakeTimers({ toFake: ['Date', 'setInterval', 'clearInterval', 'setTimeout', 'clearTimeout'], now: TEAM_NOW, shouldAdvanceTime: true });
  vi.stubGlobal('fetch', vi.fn(async (url: string, init: RequestInit = {}) => {
    const method = init.method ?? 'GET';
    const body = typeof init.body === 'string' ? JSON.parse(init.body) : undefined;
    calls.push({ method, url, body });
    const path = url.split('?')[0];
    const handler = handlers[`${method} ${url}`] ?? handlers[`${method} ${path}`];
    let got: Answer = [500, { error: `unexpected ${method} ${url}` }];
    if (handler) got = handler(body);
    else if (method === 'GET' && path === '/teams') got = [200, list];
    else if (method === 'GET' && path === '/goals/options') got = [200, OPTIONS({ driver_running: true })];
    else if (method === 'GET' && path.endsWith('/team')) got = [200, answer];
    else if (method === 'GET' && path === '/goals') got = [200, { enabled: true, goals: [detail], total: 1 }];
    else if (method === 'GET' && path === '/background/state') got = [404, {}];
    else if (method === 'GET' && path.endsWith('/tools')) got = [200, { enabled: true, grants_enabled: false }];
    else if (method === 'GET' && /^\/goals\/[^/]+$/.test(path)) got = [200, { ...detail, ref: decodeURIComponent(path.split('/')[2]) }];
    if (got[0] === 0) throw new TypeError('Failed to fetch');
    return new Response(JSON.stringify(got[1]), { status: got[0] });
  }));
  go('#/teams');
});
afterEach(() => { cleanup(); vi.unstubAllGlobals(); vi.useRealTimers(); });

const go = (hash: string) => { location.hash = hash; initRouter(); };
const posts = () => calls.filter((c) => c.method === 'POST');
const pane = () => screen.findByRole('region', { name: 'Compare three wiki tools' });
const card = async (name: string) => (await screen.findByRole('heading', { name })).closest('section') as HTMLElement;
const open = async () => { render(Teams); return pane(); };

describe('the list', () => {
  it('names each team, its members and how it stands, and shows the first that works', async () => {
    await open();
    const items = [...screen.getByRole('navigation', { name: 'Teams' }).querySelectorAll('a.item')].map((a) => a.textContent!.replace(/\s+/g, ' ').trim());
    expect(items).toEqual([
      'Compare three wiki tools G-0012, 3 members Working',
      'Weekly reading digest G-0009, 2 members Working',
      'Tidy the recipe notes G-0007, finished Nov 27 Done',
    ]);
    expect(screen.getByRole('link', { name: /Compare three/ }).getAttribute('aria-current')).toBe('page');
    expect(screen.getByRole('link', { name: 'Start a team' }).getAttribute('href')).toBe('#/goals/new?team=1');
  });

  it('shows the team that waits for the owner first', async () => {
    list = { ...teamList(), teams: [teamRow(), { ...OTHER_TEAMS[0], awaiting_count: 1 }, OTHER_TEAMS[1]] };
    render(Teams);
    await waitFor(() => expect(screen.getByRole('link', { name: /Weekly reading/ }).getAttribute('aria-current')).toBe('page'));
    expect(within(screen.getByRole('link', { name: /Weekly reading/ })).getByText('Waiting for you').classList.contains('status-pill--wait')).toBe(true);
  });

  it('keeps the team it showed when another one starts to wait', async () => {
    await open();
    list = { ...teamList(), teams: [teamRow(), { ...OTHER_TEAMS[0], awaiting_count: 1 }, OTHER_TEAMS[1]] };
    await fireEvent.click(screen.getByRole('button', { name: 'Refresh' }));
    await waitFor(() => expect(screen.getByText('Waiting for you')).toBeTruthy());
    expect(screen.getByRole('link', { name: /Compare three/ }).getAttribute('aria-current')).toBe('page');
  });

  it('no team: says so, with Start a team, and that teams are off', async () => {
    list = { enabled: true, off: 'Teams are off.', teams: [], total: 0 };
    render(Teams);
    const box = (await screen.findByText('No teams yet.')).closest('section')!;
    expect(within(box).getByText(/Teams are off\./)).toBeTruthy();
    expect(within(box).getByRole('link', { name: 'Limits and tools, Team' }).getAttribute('href')).toBe('#/limits/team');
    expect(within(box).getByRole('link', { name: 'Start a team' })).toBeTruthy();
    expect(calls.some((c) => c.url.includes('/team') && c.url !== '/teams')).toBe(false);
  });

  it.each([
    ['goals off', [200, { enabled: false, teams: [] }], /goals are off/i],
    ['not signed in', [403, { error: 'forbidden' }], 'Sign in to see teams'],
    ['a failed read', [500, { error: 'the request could not be processed' }], 'Could not load the teams: The request could not be processed.'],
    ['no answer', [0, null], 'Could not load the teams: Could not reach the server.'],
  ] as [string, Answer, string | RegExp][])('%s', async (_name, got, text) => {
    handlers['GET /teams'] = () => got;
    render(Teams);
    expect((await screen.findAllByText(text)).length).toBeGreaterThan(0);
  });
});

describe('one team', () => {
  it('says what it does, its numbers and its goal', async () => {
    const box = await open();
    expect(box.querySelector('.say')!.textContent).toBe("Working. 3 of 6 tasks done, 41% of the session's tokens used.");
    const facts = [...box.querySelectorAll('.fact')].map((f) => [f.querySelector('dt')!.textContent, f.querySelector('dd')!.textContent]);
    expect(facts).toEqual([['tokens', '412,000 of 1,000,000'], ['tasks done', '3 of 6'], ['members working now', '1 of 3'], ['planning rounds', '5 of 12']]);
    expect(within(box).getByText('521,000 of 2,000,000 of the goal')).toBeTruthy();
    expect(within(box).getByRole('link', { name: 'Open the goal' }).getAttribute('href')).toBe('#/goals/g/G-0012');
    expect(calls.filter((c) => c.url.startsWith('/goals/G-0012/team')).map((c) => c.url)[0]).toBe('/goals/G-0012/team');
  });

  it('offers only what the server offers', async () => {
    detail = goal({ actions: ['resume', 'budget', 'cancel'] });
    const box = await open();
    const names = [...box.querySelectorAll('.actions')][0].querySelectorAll('button');
    expect([...names].map((b) => b.textContent!.trim())).toEqual(['Resume', 'Add budget']);
  });

  it('a message to the coordinator is a note on the goal', async () => {
    handlers['POST /goals/G-0012/note'] = () => [200, detail];
    const box = await open();
    await fireEvent.click(within(box).getByRole('button', { name: 'Message the coordinator' }));
    expect(within(box).getByText('The coordinator reads it at its next step.')).toBeTruthy();
    await fireEvent.input(within(box).getByLabelText('Message the coordinator'), { target: { value: 'Leave Tool C out.' } });
    await fireEvent.click(within(box).getByRole('button', { name: 'Send' }));
    await within(box).findByText('Sent. The coordinator reads it at its next step.');
    expect(posts()).toEqual([{ method: 'POST', url: '/goals/G-0012/note', body: { text: 'Leave Tool C out.' } }]);
  });

  it('a message that was refused keeps its text', async () => {
    handlers['POST /goals/G-0012/note'] = () => [409, { error: 'a note can only be added to an open goal' }];
    const box = await open();
    await fireEvent.click(within(box).getByRole('button', { name: 'Message the coordinator' }));
    await fireEvent.input(within(box).getByLabelText('Message the coordinator'), { target: { value: 'Leave Tool C out.' } });
    await fireEvent.click(within(box).getByRole('button', { name: 'Send' }));
    expect((await within(box).findByRole('alert')).textContent).toBe('A note can only be added to an open goal.');
    expect((within(box).getByLabelText('Message the coordinator') as HTMLTextAreaElement).value).toBe('Leave Tool C out.');
  });

  it('Add budget raises the goal, says what one session still stops at, and sends only what changed', async () => {
    handlers['POST /goals/G-0012/budget'] = () => [200, detail];
    const box = await open();
    await fireEvent.click(within(box).getByRole('button', { name: 'Add budget' }));
    expect(within(box).getByText("Raises the goal's budget. One session still stops at 1,000,000.")).toBeTruthy();
    const yes = within(box).getByRole('button', { name: 'Yes, add budget' }) as HTMLButtonElement;
    expect(yes.disabled).toBe(true);
    await fireEvent.input(within(box).getByLabelText('Total budget of the goal (tokens)'), { target: { value: '3000000' } });
    expect(within(box).getByText(/raises the total budget from 2,000,000 to 3,000,000 tokens/)).toBeTruthy();
    await fireEvent.click(yes);
    await within(box).findByText('Budget changed.');
    expect(posts()[0]).toMatchObject({ url: '/goals/G-0012/budget', body: { total: 3_000_000 } });
  });

  it('Pause asks nothing first; Stop now asks, and No does nothing', async () => {
    handlers['POST /goals/G-0012/pause'] = () => [200, goal({ state: 'paused', pause_reason: 'owner' })];
    const box = await open();
    await fireEvent.click(within(box).getByRole('button', { name: 'Pause' }));
    await within(box).findByText('No new session starts. The session that is open goes on to its end.');
    expect(posts().map((p) => p.url)).toEqual(['/goals/G-0012/pause']);
    await fireEvent.click(within(box).getByRole('button', { name: 'Stop now' }));
    expect(within(box).getByText(/This cancels session 4/)).toBeTruthy();
    await fireEvent.click(within(box).getByRole('button', { name: 'No' }));
    expect(within(box).queryByText(/This cancels session 4/)).toBeNull();
    expect(posts()).toHaveLength(1);
  });

  it('what the coordinator asks is answered here, once, and the goal\'s tools are a link away', async () => {
    const ask = awaitingProposal();
    detail = goal({ awaiting_count: 1, awaiting: { proposals: [ask], questions: [] } });
    handlers[`POST /intentions/proposals/${ask.id}/decide`] = () => [200, { proposal_id: ask.id, short_id: ask.short_id, state: 'approved', changed: true }];
    const box = await open();
    expect(box.querySelector('.waits')!.textContent).toBe('waiting for you on 1.');
    const asks = await card('The coordinator asks');
    expect(within(asks).getByRole('link', { name: "To allow a tool for the whole goal, open the goal's tools." }).getAttribute('href')).toBe('#/goals/g/G-0012');
    expect(within(asks).getAllByRole('button').map((b) => b.textContent!.trim())).toEqual(['Yes, once', 'No']);
    await fireEvent.click(within(asks).getByRole('button', { name: 'Yes, once' }));
    await waitFor(() => expect(posts()[0]).toMatchObject({ url: `/intentions/proposals/${ask.id}/decide`, body: { decision: 'approve' } }));
  });
});

describe('which session', () => {
  it('an earlier one by its address, with its end said', async () => {
    go('#/teams/G-0012?session=2');
    answer = endedAnswer({ session: { ...endedAnswer().session!, n: 2 } });
    const box = await open();
    expect(calls.some((c) => c.url === '/goals/G-0012/team?session=2')).toBe(true);
    expect((within(box).getByLabelText('Session') as HTMLSelectElement).value).toBe('2');
    expect(within(box).getByText('Ended Nov 30')).toBeTruthy();
  });

  it('is picked by its number and day; the newest one has the bare address', async () => {
    detail = goal({ sessions: [{ n: 2, trigger: 'timer', started_at: '2026-11-28T09:00:00+00:00', ended_at: null, outcome: null, spent: 0, steps_closed: 0, summary: null }] });
    const box = await open();
    const pick = within(box).getByLabelText('Session') as HTMLSelectElement;
    expect([...pick.options].map((o) => o.textContent)).toEqual(['Session 4, Nov 30', 'Session 3', 'Session 2, Nov 28', 'Session 1']);
    await fireEvent.change(pick, { target: { value: '2' } });
    expect(location.hash).toBe('#/teams/G-0012?session=2');
  });

  it('a number that names none says so', async () => {
    go('#/teams/G-0012?session=9');
    handlers['GET /goals/G-0012/team'] = () => [404, { error: 'no' }];
    render(Teams);
    expect(await screen.findByText('G-0012 has no session 9 with a team. Choose a team from the list.')).toBeTruthy();
  });

  it('a goal that is not there says so', async () => {
    go('#/teams/G-0999');
    handlers['GET /goals/G-0999/team'] = () => [404, { error: 'no goal G-0999' }];
    handlers['GET /goals/G-0999'] = () => [404, { error: 'no goal G-0999' }];
    render(Teams);
    expect(await screen.findByText('There is no goal G-0999 here. Choose a team from the list.')).toBeTruthy();
  });
});

describe('empty and broken states', () => {
  it('a first session that has not started', async () => {
    answer = notStartedAnswer();
    detail = goal({ open_session: null });
    await open();
    expect(screen.getByText('The first session has not started.')).toBeTruthy();
    expect(screen.queryByRole('heading', { name: 'Tasks' })).toBeNull();
  });

  it('a session with no task and nothing said yet', async () => {
    answer = teamAnswer({ tasks: [], messages: [] });
    await open();
    expect(screen.getByText('No task has been given out yet.')).toBeTruthy();
    expect(screen.getByText('Nothing has been said yet.')).toBeTruthy();
    expect(screen.queryByLabelText('Replay')).toBeNull();
  });

  it('a session that ended with no task', async () => {
    answer = endedAnswer({ tasks: [] });
    await open();
    expect(screen.getByText('No task was given out in this session.')).toBeTruthy();
  });

  it('teams switched off while this one works', async () => {
    answer = teamAnswer({ off: 'Teams are off.', held: null });
    const box = await open();
    expect(within(box).getByText('Teams are off. This one can finish. No new session starts.')).toBeTruthy();
    cleanup();
    answer = teamAnswer({ off: 'Roles and tool lists for tasks are off, and a team needs them.' });
    expect(within(await open()).getByText(/a team needs them\. No new task is given out and no new session starts\./)).toBeTruthy();
  });

  it('held: the words of the hold', async () => {
    detail = goal({ open_session: null, team_held: 'teams are off' });
    answer = notStartedAnswer({ held: 'Teams are off.', off: 'Teams are off.' });
    const box = await open();
    expect(box.querySelector('.reason')!.textContent).toBe('No session starts: teams are off. Limits and tools, Team');
    expect(box.querySelector('.say b')!.textContent).toBe('Held.');
    expect(box.querySelector('.reason a')!.getAttribute('href')).toBe('#/limits/team');
  });

  it('held by another limit', async () => {
    detail = goal({ open_session: null });
    answer = endedAnswer({ held: 'the most goal sessions allowed at once are open' });
    const box = await open();
    expect(box.querySelector('.reason')!.textContent).toBe('No session starts: the most goal sessions allowed at once are open.');
    expect(box.querySelector('.reason a')).toBeNull(); // the number may be the goal's own
  });

  it('the check is not turned on', async () => {
    answer = teamAnswer({ check: 'refuse' });
    const box = await open();
    expect(within(box).getByText(/Members that can go online are not started\./).textContent).toBe('Members that can go online are not started. See Limits and tools, Team.');
  });

  it('a poll that failed keeps what was read and says since when', async () => {
    await open();
    handlers['GET /goals/G-0012/team'] = () => [0, null];
    await vi.advanceTimersByTimeAsync(5_100);
    expect((await screen.findByText(/Not updated since/)).textContent).toBe('Not updated since 09:58 UTC. Could not reach the server.');
    expect(screen.getByText("Find this year's prices", { exact: false, selector: '.open' })).toBeTruthy();
  });

  it('a team that cannot be read at all says so', async () => {
    handlers['GET /goals/G-0012/team'] = () => [500, { error: 'the request could not be processed' }];
    render(Teams);
    expect(await screen.findByText('Could not load G-0012: The request could not be processed.')).toBeTruthy();
  });

  it('removed texts and files that are gone', async () => {
    answer = endedAnswer({ tasks: [teamTask({ files: [], files_gone: true, cleared: true, brief: 'Removed after 90 days.', done_when: 'Removed after 90 days.' })] });
    await open();
    const tasks = await card('Tasks');
    await fireEvent.click(within(tasks).getByRole('button', { name: '1. Read about Tool A' }));
    expect(within(tasks).getAllByText('Removed after 90 days.')).toHaveLength(1);
    expect(within(tasks).getByText('Its files are gone.')).toBeTruthy();
    expect(within(await card('Messages')).getAllByText('Text removed after 14 days.')).toHaveLength(2);
  });
});

describe('tasks, messages, members and the picture', () => {
  it('a task opens what it was asked, may use, was given and made', async () => {
    await open();
    const tasks = await card('Tasks');
    const rows = [...tasks.querySelectorAll('tr.task')].map((r) => [...r.querySelectorAll('td')].map((td) => td.textContent!.trim()));
    expect(rows[2]).toEqual(['3. Write the page', 'Writer', 'Sonnet 5.5', 'Done', '118,000 of 150,000']);
    expect(rows[4].slice(3)).toEqual(['Working', 'not known yet']);
    expect(rows[5].slice(3)).toEqual(['Check found a problem', '0 of 150,000']);
    const button = within(tasks).getByRole('button', { name: '3. Write the page' });
    await fireEvent.click(button);
    expect(button.getAttribute('aria-expanded')).toBe('true');
    const more = tasks.querySelector('tr.more')!;
    expect(more.textContent).toContain('Read files, Write files');
    expect(more.textContent).toContain('tool-a.md, tools-b-c.md');
    expect(more.textContent).toContain('draft.md');
    expect(more.textContent).toContain('2 about this task');
    await fireEvent.click(button);
    expect(tasks.querySelector('tr.more')).toBeNull();
  });

  it('a task that was not started says why, and one cut off says it ran again', async () => {
    await open();
    const tasks = await card('Tasks');
    await fireEvent.click(within(tasks).getByRole('button', { name: /^6\./ }));
    expect(within(tasks).getByText('The check found details it does not need. It may be tried once more.')).toBeTruthy();
    await fireEvent.click(within(tasks).getByRole('button', { name: /^4\./ }));
    expect(within(tasks).getByText('Started again after a restart.')).toBeTruthy();
  });

  it('says how many tasks were dropped or replaced, beside the count without them', async () => {
    answer = teamAnswer({ tasks: TASKS.map((t) => (t.n === 4 ? { ...t, dropped: true } : t)) });
    const box = await open();
    expect(box.querySelector('.say')!.textContent).toContain('3 of 5 tasks done, 1 more dropped or replaced');
    expect(within(box).getByText('1 more dropped or replaced, at most 8 in a session')).toBeTruthy();
    expect((await card('Tasks')).textContent).toContain('Failed, dropped');
  });

  it('messages, the newest first, narrowed by kind', async () => {
    answer = teamAnswer({ messages: [...MESSAGES, ASK] });
    await open();
    const log = await card('Messages');
    const texts = () => [...log.querySelectorAll('.line .who')].map((w) => w.textContent);
    expect(texts()).toHaveLength(MESSAGES.length + 1);
    expect(texts()[0]).toBe('Coordinator to You');
    await fireEvent.click(within(log).getByRole('button', { name: 'Checks' }));
    expect(texts()).toEqual(['Check to Coordinator', 'Check to Coordinator']);
    await fireEvent.click(within(log).getByRole('button', { name: 'Requests' }));
    expect(texts()).toEqual(['Coordinator to You']);
    expect(within(log).getByText('Members cannot ask for more yet. A member that lacks a tool ends its task and says so in its result.')).toBeTruthy();
  });

  it('a kind with no line says so', async () => {
    await open();
    const log = await card('Messages');
    await fireEvent.click(within(log).getByRole('button', { name: 'Requests' }));
    expect(within(log).getByText('Nothing has been asked yet.')).toBeTruthy();
  });

  it('choosing a line marks it in the picture and shows its whole text', async () => {
    const { container } = render(Teams);
    await pane();
    const log = await card('Messages');
    const first = log.querySelector<HTMLButtonElement>('.line')!;
    expect(first.querySelector('.text')!.classList.contains('cut')).toBe(true);
    expect(container.querySelectorAll('svg .dot.on')).toHaveLength(0);
    await fireEvent.click(first);
    expect(first.getAttribute('aria-pressed')).toBe('true');
    expect(first.querySelector('.text')!.classList.contains('cut')).toBe(false);
    expect(container.querySelectorAll('svg .dot.on')).toHaveLength(1);
  });

  it('choosing a line in the picture marks it in the log', async () => {
    const { container } = render(Teams);
    await pane();
    await fireEvent.click(container.querySelectorAll('svg .hit')[0]);
    expect((await card('Messages')).querySelector('.line.on .text')!.textContent).toContain('Session 4.');
  });

  it('replay dims what comes later, says where it is, and goes back to the newest', async () => {
    const { container } = render(Teams);
    await pane();
    const slider = screen.getByLabelText('Replay') as HTMLInputElement;
    expect(slider.value).toBe(String(MESSAGES.length));
    expect(container.querySelectorAll('svg .dim')).toHaveLength(0);
    await fireEvent.input(slider, { target: { value: '4' } });
    expect(screen.getByText(`09:08 UTC, message 4 of ${MESSAGES.length}`)).toBeTruthy();
    expect(container.querySelectorAll('svg .dim').length).toBeGreaterThan(5);
    expect((await card('Messages')).querySelectorAll('.line.later')).toHaveLength(MESSAGES.length - 4);
    await fireEvent.input(slider, { target: { value: String(MESSAGES.length) } });
    expect(container.querySelectorAll('svg .dim')).toHaveLength(0);
    answer = teamAnswer({ messages: [...MESSAGES, ASK] });
    await vi.advanceTimersByTimeAsync(5_100);
    await waitFor(() => expect(slider.value).toBe(String(MESSAGES.length + 1)));
    expect(container.querySelectorAll('svg .dim')).toHaveLength(0); // at the newest it follows what is said next
  });

  it('the picture has a bar for each task that began and says itself in words', async () => {
    const { container } = render(Teams);
    await pane();
    expect(container.querySelector('svg')!.getAttribute('aria-label')).toBe(`How the team is working: 3 members, 5 tasks begun, ${MESSAGES.length} messages.`);
    expect(container.querySelectorAll('svg g .bar')).toHaveLength(1 + TASKS.filter((t) => t.started_at).length);
    expect([...container.querySelectorAll('.names span')].map((s) => s.textContent)).toEqual(['You', 'Coordinator', 'Researcher 1', 'Researcher 2', 'Writer', 'Check']);
  });

  it('the coordinator is named by what its chain does, the members by their newest task', async () => {
    await open();
    const members = await card('Members');
    expect([...members.querySelectorAll('li')].map((li) => [li.querySelector('b')!.textContent, li.querySelector('.status-pill')!.textContent])).toEqual([
      ['Coordinator', 'Waiting'], ['Researcher 1', 'Working'], ['Researcher 2', 'Free'], ['Writer', 'Free'],
    ]);
  });
});

describe('names and files a model wrote', () => {
  it('a member called Check, or as another one is but for its case, is shown', async () => {
    answer = teamAnswer({
      tasks: ['Check', 'check', 'Writer', 'writer', 'You'].map((member, i) => teamTask({ n: i + 1, member })),
      messages: [...MESSAGES, { ...MESSAGES[0], id: 900, sender: 'Check', recipient: 'Coordinator' }],
    });
    const { container } = render(Teams);
    await pane();
    expect([...container.querySelectorAll('.names span')].map((s) => s.textContent)).toEqual(['You', 'Coordinator', 'Check', 'Writer']);
    expect((await card('Members')).querySelectorAll('li').length).toBeGreaterThan(2);
  });

  it('files that read alike are each shown, and the row opens and stays current', async () => {
    answer = teamAnswer({ tasks: [teamTask({ files: ['ab.md', 'ab.md', ''] })], messages: MESSAGES.map((m) => ({ ...m, files: ['x', 'x'] })) });
    await open();
    const tasks = await card('Tasks');
    await fireEvent.click(within(tasks).getByRole('button', { name: '1. Read about Tool A' }));
    expect([...tasks.querySelectorAll('.files span')].map((s) => s.textContent)).toEqual(['ab.md', 'ab.md', '']);
    answer = teamAnswer({ tasks: [teamTask({ files: ['ab.md', 'ab.md', 'ab.md'], title: 'Changed' })] });
    await vi.advanceTimersByTimeAsync(5_100);
    expect(await within(tasks).findByRole('button', { name: '1. Changed' })).toBeTruthy();
  });

  it('no list on the screen is keyed by a text a model or a file system wrote', () => {
    const keys = ['Teams.svelte', 'teams/TeamPane.svelte', 'teams/TeamTimeline.svelte', 'teams/TeamTasks.svelte', 'teams/TeamMessages.svelte', 'teams/TeamMembers.svelte']
      .flatMap((file) => [...readFileSync(join(__dirname, file), 'utf-8').matchAll(/\{#each [^}]*\(([^()]+)\)\}/g)].map((m) => m[1]));
    expect(new Set(keys)).toEqual(new Set(['row.id', 'n', 'action', 'r', 'at', 'd.m.id', 'i', 'task.n', 'm.id']));
  });
});

describe('a goal with no team', () => {
  it('says so, with a way to the goal, and offers nothing of a team', async () => {
    go('#/teams/G-0003');
    const none = { members: null, tasks: null, rounds: null, session_tokens: null, task_tokens: null } as unknown as TeamAnswer['limits'];
    answer = notStartedAnswer({ team: false, limits: none });
    detail = goalDetail({ ref: 'G-0003' });
    render(Teams);
    const said = await screen.findByText(/This goal has no team\./);
    expect(within(said).getByRole('link', { name: 'Open the goal' }).getAttribute('href')).toBe('#/goals/g/G-0003');
    expect(screen.queryByRole('button', { name: 'Add budget' })).toBeNull();
  });
});

describe('reading again', () => {
  it('keeps the team and its list of sessions while another session is read', async () => {
    const box = await open();
    const pick = within(box).getByLabelText('Session') as HTMLSelectElement;
    pick.focus();
    let answered = () => {};
    const held = new Promise<void>((resolve) => { answered = resolve; });
    const real = globalThis.fetch;
    vi.stubGlobal('fetch', vi.fn(async (url: string, init?: RequestInit) => {
      if (url.includes('session=2')) await held;
      return real(url, init);
    }));
    await fireEvent.change(pick, { target: { value: '2' } });
    window.dispatchEvent(new HashChangeEvent('hashchange'));
    expect(await within(box).findByText('Reading session 2…')).toBeTruthy();
    expect(document.activeElement).toBe(pick);
    answer = endedAnswer({ session: { ...endedAnswer().session!, n: 2 }, open_session: 4 });
    answered();
    expect(await within(box).findByText('Session 2, ended Nov 30.')).toBeTruthy();
    expect(document.activeElement).toBe(pick);
  });

  it('an earlier session that cannot be read says so, and the one shown stays', async () => {
    const box = await open();
    handlers['GET /goals/G-0012/team?session=2'] = () => [0, null];
    go('#/teams/G-0012?session=2');
    window.dispatchEvent(new HashChangeEvent('hashchange'));
    expect(await within(box).findByText('Could not read session 2. Could not reach the server.')).toBeTruthy();
  });

  it('reads a session that has ended as often as the list, and at once on Refresh', async () => {
    answer = endedAnswer();
    detail = goal({ open_session: null });
    await open();
    const reads = () => calls.filter((c) => c.url.startsWith('/goals/G-0012/team')).length;
    const first = reads();
    await vi.advanceTimersByTimeAsync(10_200);
    expect(reads()).toBe(first);
    await vi.advanceTimersByTimeAsync(10_200);
    expect(reads()).toBe(first + 1);
    await fireEvent.click(screen.getByRole('button', { name: 'Refresh' }));
    await waitFor(() => expect(reads()).toBe(first + 2));
  });

  it('reads nothing in a tab that was opened hidden, until it is shown', async () => {
    const hidden = vi.spyOn(document, 'hidden', 'get').mockReturnValue(true);
    render(Teams);
    await vi.advanceTimersByTimeAsync(16_000);
    expect(calls.filter((c) => c.url === '/teams').length).toBeLessThanOrEqual(1);
    hidden.mockReturnValue(false);
    document.dispatchEvent(new Event('visibilitychange'));
    expect(await pane()).toBeTruthy();
    hidden.mockRestore();
  });

  it('asks for the lines after the ones at hand, every few seconds', async () => {
    answer = teamAnswer({ messages: Array.from({ length: 30 }, (_, i) => ({ ...MESSAGES[0], id: i + 1 })) });
    await open();
    await vi.advanceTimersByTimeAsync(5_100);
    await waitFor(() => expect(calls.filter((c) => c.url === '/goals/G-0012/team?after=10').length).toBe(1));
  });

  it('Refresh reads the whole log again', async () => {
    answer = teamAnswer({ messages: Array.from({ length: 30 }, (_, i) => ({ ...MESSAGES[0], id: i + 1 })) });
    await open();
    const before = calls.filter((c) => c.url === '/goals/G-0012/team').length;
    await fireEvent.click(screen.getByRole('button', { name: 'Refresh' }));
    await waitFor(() => expect(calls.filter((c) => c.url === '/goals/G-0012/team').length).toBe(before + 1));
  });
});

describe('texts are text', () => {
  it('what a member wrote is never markup', async () => {
    const evil = '<img src=x onerror="document.title=1">';
    answer = teamAnswer({ messages: [{ ...MESSAGES[0], body: evil, files: [evil] }], tasks: [teamTask({ title: evil, brief: evil, files: [evil], member: 'Researcher 1' })] });
    const { container } = render(Teams);
    await pane();
    await fireEvent.click(container.querySelector('.open')!);
    expect(container.querySelector('img')).toBeNull();
    expect(container.textContent).toContain(evil);
    for (const file of ['Teams.svelte', 'teams/TeamPane.svelte', 'teams/TeamTimeline.svelte', 'teams/TeamTasks.svelte', 'teams/TeamMessages.svelte', 'teams/TeamMembers.svelte']) {
      expect(markupOf(readFileSync(join(__dirname, file), 'utf-8')), file).not.toContain('{@html');
    }
  });
});

describe('the phone layout', () => {
  it('one column below 1040px, the tasks stacked where their card is narrow, the facts two up', () => {
    const css = (file: string) => readFileSync(join(__dirname, file), 'utf-8').replace(/\r\n/g, '\n');
    expect(styleBlocks(css('Teams.svelte'))).toMatch(/@media \(max-width: 1040px\) \{\s*\.split \{ grid-template-columns: minmax\(0, 1fr\); \}/);
    expect(styleBlocks(css('teams/TeamTasks.svelte'))).toMatch(/@container \(max-width: 46rem\) \{\s*table, tbody, tr, td \{ display: block; \}/);
    expect(parseBlocks(styleBlocks(css('teams/TeamTasks.svelte'))).get('.tasks')).toEqual({ 'container-type': 'inline-size' });
    expect(parseBlocks(styleBlocks(css('teams/TeamTasks.svelte'))).get('.task td:first-child')).toMatchObject({ 'min-width': '11rem' });
    expect(styleBlocks(css('teams/TeamTasks.svelte'))).not.toContain('break-word'); // a long word breaks, at any width
    expect(styleBlocks(css('teams/TeamPane.svelte'))).toMatch(/@media \(max-width: 640px\) \{\s*\.facts \{ grid-template-columns: repeat\(2/);
    expect(parseBlocks(styleBlocks(css('teams/TeamTimeline.svelte'))).get('.scroll')).toMatchObject({ 'overflow-x': 'auto' });
  });
});

describe('the goal and its team, from each other', () => {
  it('the goal says it has a team, its numbers, why no session starts, and links to it', async () => {
    detail = goal({ open_session: null, team_held: 'teams are off', next_wake_at: '2026-11-30T09:00:00+00:00' });
    go('#/goals/g/G-0012');
    const { container } = render(Goals);
    expect((await screen.findByRole('link', { name: 'Open the team' })).getAttribute('href')).toBe('#/teams/G-0012');
    expect(screen.getAllByText('No session starts: teams are off')).toHaveLength(1);
    expect(container.querySelector('.item-line')!.textContent).toContain('No session starts: teams are off.');
    expect(screen.getByText(/Members: 3\. Tasks in one session: 8\./)).toBeTruthy();
    expect(container.querySelector('.item-state')!.textContent).toContain('Team');
  });

  it('a goal without a team says nothing of one', async () => {
    detail = goalDetail({ ref: 'G-0012' });
    go('#/goals/g/G-0012');
    render(Goals);
    await screen.findByRole('heading', { name: 'Tidy the notes' });
    expect(screen.queryByText('Team')).toBeNull();
    expect(screen.queryByRole('link', { name: 'Open the team' })).toBeNull();
  });
});
