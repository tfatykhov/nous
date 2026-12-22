// Test-only: answers of GET /teams and GET /goals/{ref}/team (nous/api/goal_routes.py, nous/goals/team_view.py) in their
// real shape, with made-up values. tests/test_goal_teams_screen.py holds the types to the server's fields.
import type { TeamAnswer, TeamList, TeamMessage, TeamRow, TeamTask } from '../teams';

/** 09:58 of the made-up session's day. */
export const TEAM_NOW = Date.parse('2026-11-30T09:58:00Z');
const at = (clock: string) => `2026-11-30T${clock}:00+00:00`;

export const TEAM_LIMITS = { members: 3, tasks: 8, rounds: 12, session_tokens: 1_000_000, task_tokens: 150_000 };

export function teamRow(over: Partial<TeamRow> = {}): TeamRow {
  return {
    id: '00000000-0000-4000-8000-000000000012',
    ref: 'G-0012',
    title: 'Compare three wiki tools',
    state: 'active',
    pause_reason: null,
    preset: 'small',
    proposed_by: 'owner',
    total_budget: 2_000_000,
    day_budget: 500_000,
    spent_total: 521_000,
    spent_today: 521_000,
    deadline_at: '2026-12-03T09:04:00+00:00',
    next_wake_at: '2026-11-30T11:04:00+00:00',
    open_session: 4,
    pending_request: null,
    awaiting_count: 0,
    mode: 'contained',
    updated_at: at('09:04'),
    team: true,
    team_held: null,
    finished_at: null,
    latest: { n: 4, started_at: at('09:04'), ended_at: null, members: 3 },
    ...over,
  };
}

export const OTHER_TEAMS: TeamRow[] = [
  teamRow({
    id: '00000000-0000-4000-8000-000000000009', ref: 'G-0009', title: 'Weekly reading digest', open_session: 2,
    latest: { n: 2, started_at: at('08:30'), ended_at: null, members: 2 },
  }),
  teamRow({
    id: '00000000-0000-4000-8000-000000000007', ref: 'G-0007', title: 'Tidy the recipe notes', state: 'done', open_session: null,
    next_wake_at: null, finished_at: '2026-11-27T18:12:00+00:00',
    latest: { n: 1, started_at: '2026-11-27T17:00:00+00:00', ended_at: '2026-11-27T18:12:00+00:00', members: 1 },
  }),
];

export const teamList = (first: Partial<TeamRow> = {}, off: string | null = null): TeamList => ({
  enabled: true,
  off,
  teams: [teamRow(first), ...OTHER_TEAMS],
  total: 3,
});

export function teamTask(over: Partial<TeamTask> = {}): TeamTask {
  return {
    n: 1,
    member: 'Researcher 1',
    side: 'out',
    title: 'Read about Tool A',
    brief: 'Read what Tool A says about price, search and export. Put each source beside its claim.',
    done_when: 'Price, search and export each have a source.',
    model: 'claude-sonnet-5-5',
    role: null,
    tools: ['web_search', 'web_fetch', 'write_file'],
    tool_labels: ['Search the web', 'Read a web page', 'Write files'],
    inputs: [],
    continues: null,
    state: 'done',
    not_started: null,
    after: [],
    pending: [],
    blocked_by: null,
    dropped: false,
    replaced_by: null,
    asked: false,
    check_rounds: 1,
    tokens: 96_000,
    token_cap: 150_000,
    lost_runs: 0,
    run_id: '00000000-0000-4000-8000-0000000000a1',
    started_at: at('09:08'),
    completed_at: at('09:23'),
    created_at: at('09:08'),
    files: ['tool-a.md'],
    files_gone: false,
    cleared: false,
    ...over,
  };
}

const WRITER = { member: 'Writer', side: 'private', tools: ['read_file', 'write_file'], tool_labels: ['Read files', 'Write files'] };

export const TASKS: TeamTask[] = [
  teamTask(),
  teamTask({
    n: 2, member: 'Researcher 2', title: 'Read about Tools B and C', brief: 'The same for Tool B and Tool C.', tokens: 71_000,
    model: 'claude-haiku-5-5', check_rounds: 2, run_id: '00000000-0000-4000-8000-0000000000a2', started_at: at('09:14'),
    completed_at: at('09:32'), created_at: at('09:09'), files: ['tools-b-c.md', 'sources.md'],
  }),
  teamTask({
    n: 3, ...WRITER, title: 'Write the page', brief: 'One page, 900 words at most. Say plainly that Tool C does not describe export.',
    done_when: 'The page holds every claim of both notes.', tokens: 118_000, inputs: ['intentions/r/tasks/1/tool-a.md', 'intentions/r/tasks/2/tools-b-c.md'],
    run_id: '00000000-0000-4000-8000-0000000000a3', started_at: at('09:36'), completed_at: at('09:45'), created_at: at('09:35'), files: ['draft.md'],
  }),
  teamTask({
    n: 4, title: 'Check the claims', brief: 'Open each source of the draft and say which claim does not hold.', state: 'failed', tokens: 24_000,
    run_id: '00000000-0000-4000-8000-0000000000a4', started_at: at('09:46'), completed_at: at('09:49'), created_at: at('09:46'), files: [], lost_runs: 1,
  }),
  teamTask({
    n: 5, title: "Find this year's prices", brief: "Find this year's price for Tool A and Tool B.", state: 'working', tokens: null, continues: 1,
    run_id: '00000000-0000-4000-8000-0000000000a5', started_at: at('09:52'), completed_at: null, created_at: at('09:51'), files: [],
  }),
  teamTask({
    n: 6, member: 'Researcher 2', title: 'Look for an export page of Tool C', state: 'not started', not_started: 'found', tokens: null,
    run_id: null, started_at: null, completed_at: null, created_at: at('09:53'), files: [],
  }),
];

let id = 0;
function line(clock: string, sender: string, recipient: string, kind: TeamMessage['kind'], body: string, over: Partial<TeamMessage> = {}): TeamMessage {
  id += 1;
  return { id, at: at(clock), sender, recipient, kind, body, cleared: false, task: null, files: [], ...over };
}

export const MESSAGES: TeamMessage[] = [
  line('09:04', 'You', 'Coordinator', 'goal', 'Session 4. Compare three wiki tools\nDone when: one page compares the three tools on price, search and export, and every claim has a source.'),
  line('09:07', 'First task', 'Coordinator', 'report', 'Two readers, one for Tool A and one for Tools B and C, then a writer and a check.'),
  line('09:08', 'Check', 'Coordinator', 'check', 'Researcher 1, Read about Tool A: Nothing the task does not need.', { task: 1 }),
  line('09:08', 'Coordinator', 'Researcher 1', 'task', 'Task 1: Read about Tool A\nRead what Tool A says about price, search and export. Put each source beside its claim.\nDone when: Price, search and export each have a source.', { task: 1 }),
  line('09:09', 'Coordinator', 'Check', 'task', 'Task 2: Read about Tools B and C\nThe same for Tool B and Tool C, for the team in Springfield.\nDone when: each has a source.', { task: 2 }),
  line('09:10', 'Check', 'Coordinator', 'check', "Researcher 2, Read about Tools B and C: 'for the team in Springfield': the place is not needed.", { task: 2 }),
  line('09:13', 'Coordinator', 'Researcher 2', 'task', 'Task 2: Read about Tools B and C\nThe same for Tool B and Tool C.\nDone when: each has a source.', { task: 2 }),
  line('09:23', 'Researcher 1', 'Coordinator', 'report', '11 claims, 11 sources.', { task: 1, files: ['tool-a.md'] }),
  line('09:27', 'You', 'Coordinator', 'note', 'Leave out plans for schools.'),
  line('09:32', 'Researcher 2', 'Coordinator', 'report', '19 claims, 18 sources. Tool C says nothing about export.', { task: 2, files: ['tools-b-c.md', 'sources.md'] }),
  line('09:35', 'Coordinator', 'Writer', 'task', 'Task 3: Write the page\nOne page, 900 words at most. Say plainly that Tool C does not describe export.\nDone when: The page holds every claim of both notes.', { task: 3 }),
  line('09:45', 'Writer', 'Coordinator', 'report', 'A draft of 900 words.', { task: 3, files: ['draft.md'] }),
  line('09:46', 'Coordinator', 'Researcher 1', 'task', 'Task 4: Check the claims\nOpen each source of the draft and say which claim does not hold.\nDone when: each claim is checked.', { task: 4 }),
  line('09:49', 'Researcher 1', 'Coordinator', 'report', 'Stopped by a restart, did not finish.', { task: 4 }),
  line('09:50', 'Nous', 'Coordinator', 'limit', 'Not given: Researcher 1 is still on task 4.'),
  line('09:51', 'Coordinator', 'Researcher 1', 'task', "Task 5, redoing task 1: Find this year's prices\nFind this year's price for Tool A and Tool B.\nDone when: both prices have a source.", { task: 5 }),
];

export const ASK = line('09:55', 'Coordinator', 'You', 'ask_owner', 'Asks to use: Use a website in a browser\nThe price of Tool B stands behind a form.\nurl: https://tool-b.example.com/prices');

export function teamAnswer(over: Partial<TeamAnswer> = {}): TeamAnswer {
  return {
    enabled: true,
    held: null,
    team: true,
    limits: TEAM_LIMITS,
    sessions: [1, 2, 3, 4],
    open_session: 4,
    off: null,
    check: 'check',
    session: { n: 4, started_at: at('09:04'), ended_at: null, outcome: null, tokens: 412_000, reserved: 300_000, turns: 5 },
    coordinator: {
      model: 'claude-opus-5-5',
      phase: 'results',
      planning_started_at: at('09:04'),
      planning_completed_at: at('09:07'),
      decisions: [
        { at: at('09:10'), decision: 'continue' },
        { at: at('09:14'), decision: 'continue' },
        { at: at('09:35'), decision: 'continue' },
        { at: at('09:46'), decision: 'continue' },
        { at: at('09:54'), decision: 'continue' },
      ],
    },
    tasks: TASKS,
    messages: MESSAGES,
    ...over,
  };
}

/** An earlier session, over: its tasks done, its folder cleaned up, its texts past their time. */
export function endedAnswer(over: Partial<TeamAnswer> = {}): TeamAnswer {
  const tasks = TASKS.slice(0, 3).map((t, i) => ({ ...t, files: i === 1 ? [] : t.files, files_gone: i === 1 }));
  return teamAnswer({
    open_session: null,
    session: { n: 4, started_at: at('09:04'), ended_at: at('09:47'), outcome: 'step_closed', tokens: 702_000, reserved: 0, turns: 6 },
    coordinator: { ...teamAnswer().coordinator!, phase: 'ended', decisions: teamAnswer().coordinator!.decisions.slice(0, 3) },
    tasks,
    messages: MESSAGES.slice(0, 12).map((m) => (m.kind === 'check' ? { ...m, body: '', cleared: true } : m)),
    ...over,
  });
}

/** A goal whose first session has not started. */
export const notStartedAnswer = (over: Partial<TeamAnswer> = {}): TeamAnswer =>
  teamAnswer({ sessions: [], open_session: null, session: null, coordinator: null, tasks: [], messages: [], ...over });
