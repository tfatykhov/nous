// F124: the Teams screen's types, requests and words. The answers are those of nous/api/goal_routes.py (GET /teams, GET
// /goals/{ref}/team) and nous/goals/team_view.py; every word for a state, and every sentence of an empty or broken
// place, is here. Text a member, the coordinator or a web page wrote (a brief, a report, a file's name) is shown as a
// text node only.

import { apiRequest } from './api';
import { fmtClockUtc, fmtDay, fmtUtc } from './harness';
import { PILL, formatNumber, goalPath, spentPercent, stateWord, type GoalAttachment, type GoalDetail, type GoalRow, type TeamLimits, type Tone } from './goals';

// ── Answers ─────────────────────────────────────────────────────────────────

export interface LatestSession {
  n: number;
  started_at: string;
  ended_at: string | null;
  /** How many members it gave a task. */
  members: number;
}

/** A goal with a team. `latest`: its latest session with a team. */
export interface TeamRow extends GoalRow {
  finished_at: string | null;
  latest: LatestSession | null;
}

/** GET /teams. `off`: why no team may start, null when one may. */
export interface TeamList {
  enabled: boolean;
  off?: string | null;
  teams: TeamRow[];
  total?: number;
}

export interface Decision {
  at: string;
  decision: string | null;
}

/** What the coordinator of the session does now, when its first task planned, and when it decided. */
export interface Coordinator {
  model: string;
  phase: string;
  planning_started_at: string | null;
  planning_completed_at: string | null;
  decisions: Decision[];
}

export interface TeamSession {
  n: number;
  started_at: string;
  ended_at: string | null;
  outcome: string | null;
  tokens: number;
  reserved: number;
  /** Planning rounds used. */
  turns: number;
}

export interface TeamTask {
  n: number;
  member: string;
  side: string;
  title: string;
  brief: string;
  done_when: string;
  model: string;
  role: string | null;
  tools: string[];
  tool_labels: string[];
  inputs: string[];
  continues: number | null;
  state: string;
  not_started: 'found' | 'found_twice' | 'waiting' | 'blocked' | 'dropped' | null;
  /** The numbers of the tasks it waits on. */
  after: number[];
  /** Of those, while it waits, the ones not done yet. */
  pending: number[];
  /** The task that kept a blocked one from starting; null when something else did. */
  blocked_by: number | null;
  /** The coordinator dropped it. */
  dropped: boolean;
  /** The newest redo of a task that was dropped or never started. */
  replaced_by: number | null;
  /** The owner has a request to start it. */
  asked: boolean;
  check_rounds: number;
  /** null until its run reported. */
  tokens: number | null;
  token_cap: number;
  extended_to?: number;
  extensions?: number;
  partial_report?: string;
  lost_runs: number;
  run_id: string | null;
  started_at: string | null;
  completed_at: string | null;
  created_at: string;
  /** The files in its folder now; `files_gone`: its report named files and the folder has none. */
  files: string[];
  files_gone: boolean;
  /** Its long texts were removed 90 days after the goal ended. */
  cleared: boolean;
}

export type Kind = 'goal' | 'task' | 'check' | 'report' | 'ask_owner' | 'answer' | 'note' | 'limit';

export interface TeamMessage {
  id: number;
  at: string;
  sender: string;
  recipient: string;
  kind: Kind;
  body: string;
  cleared: boolean;
  /** The task it is about, by its number. */
  task: number | null;
  files: string[];
}

/** GET /goals/{ref}/team. `held`: why the next session does not start now; `check`: the owner's setting for members
 * that can go online. */
export interface TeamAnswer {
  enabled: boolean;
  held: string | null;
  team: boolean;
  limits: TeamLimits;
  sessions: number[];
  open_session: number | null;
  off: string | null;
  check: string;
  session: TeamSession | null;
  coordinator: Coordinator | null;
  tasks: TeamTask[];
  messages: TeamMessage[];
}

// ── Requests ────────────────────────────────────────────────────────────────

/** The server sends at most this many lines at once. */
export const MESSAGES_PAGE = 200;
/** How many of the lines at hand are read again: two lines written at once can land in either order. */
const OVERLAP = 20;

export const readTeams = (signal?: AbortSignal) => apiRequest<TeamList>('/teams', 'GET', undefined, signal);

/** `only`: the log's lines alone, for the pages of a long log after the first. */
export const teamPath = (ref: string, session: number | null, after: number, only = false) => {
  const query = new URLSearchParams();
  if (session !== null) query.set('session', String(session));
  if (after > 0) query.set('after', String(after));
  if (only) query.set('only', 'messages');
  const text = query.toString();
  return `${goalPath(ref)}/team${text ? `?${text}` : ''}`;
};

/** One session, with its whole log: the lines after the ones at hand are read (`known`, of that same session), page by
 * page, and put with them. Another session than the one the lines are of starts from none. */
export async function readTeam(
  ref: string, session: number | null, known: { n: number | null; lines: TeamMessage[] }, signal?: AbortSignal,
): Promise<TeamAnswer> {
  const read = (n: number | null, after: number, only = false) =>
    apiRequest<TeamAnswer>(teamPath(ref, n, after, only), 'GET', undefined, signal);
  let lines = known.lines;
  let answer = await read(session, cursorOf(lines));
  if ((answer.session?.n ?? null) !== known.n && lines.length) {
    lines = [];
    answer = await read(answer.session?.n ?? session, 0);
  }
  lines = mergeMessages(lines, answer.messages);
  let page = answer.messages;
  while (page.length >= MESSAGES_PAGE) {
    page = (await read(answer.session!.n, page[page.length - 1].id, true)).messages;
    lines = mergeMessages(lines, page);
  }
  return { ...answer, messages: lines };
}

/** The id after which the lines are read next. */
export function cursorOf(lines: TeamMessage[]): number {
  const ids = lines.map((m) => m.id).sort((a, b) => a - b);
  return ids.length > OVERLAP ? ids[ids.length - 1 - OVERLAP] : 0;
}

/** The lines of both, each once (the newer answer's), in the order they were said. */
export function mergeMessages(before: TeamMessage[], more: TeamMessage[]): TeamMessage[] {
  const byId = new Map(before.map((m) => [m.id, m]));
  for (const m of more) byId.set(m.id, m);
  return [...byId.values()].sort((a, b) => Date.parse(a.at) - Date.parse(b.at) || a.id - b.id);
}

// ── Words ───────────────────────────────────────────────────────────────────

export const TEAMS_SUBTITLE = 'Who is working on a goal, what they said to each other, and what they made.';
export const NO_TEAMS_TEXT = 'No teams yet.';
export const NO_TEAMS_MORE = 'A team is a coordinator and a few members that work on one goal. Start one, or turn teams on first.';
export const START_LABEL = 'Start a team';
export const GOAL_OF_TEAM_LABEL = 'Open the goal';
export const TEAM_SETTINGS_LABEL = 'Limits and tools, Team';
export const NOT_STARTED_TEXT = 'The first session has not started.';
export const NO_TEAM_TEXT = 'This goal has no team.';
export const NO_TASKS_TEXT = 'No task has been given out yet.';
export const NO_TASKS_ENDED_TEXT = 'No task was given out in this session.';
export const NO_MESSAGES_TEXT = 'Nothing has been said yet.';
export const NO_KIND_TEXT: Record<string, string> = {
  task: 'No task has been given out yet.',
  check: 'No brief has been checked yet.',
  ask: 'Nothing has been asked yet.',
  report: 'No result has come in yet.',
};
export const ASKS_NOTE = 'Members cannot ask for more yet. A member that lacks a tool ends its task and says so in its result.';
/** The server's words while the owner's switch is off (nous/goals/team.py). */
export const TEAMS_OFF = 'Teams are off.';
/** Said of a team that works while none may start: with the switch off it finishes; with roles and tool lists off it is
 * given no new task. */
export const offText = (off: string) =>
  off === TEAMS_OFF ? `${off} This one can finish. No new session starts.` : `${off} No new task is given out and no new session starts.`;
export const CHECK_REFUSES_TEXT = 'Members that can go online are not started.';
export const FILES_GONE_TEXT = 'Its files are gone.';
export const LINE_CLEARED_TEXT: Record<'check' | 'other', string> = {
  check: 'Text removed after 14 days.',
  other: 'Text removed after 90 days.',
};
/** What the server puts in place of a task's long texts (nous/goals/team_log.py). */
export const CLEARED = 'Removed after 90 days.';
export const RESTARTED_TEXT = 'Started again after a restart.';
export const MESSAGE_LABEL = 'Message the coordinator';
export const MESSAGE_HINT = 'The coordinator reads it at its next step.';
export const MESSAGE_SENT = 'Sent. The coordinator reads it at its next step.';
export const ADD_BUDGET_LABEL = 'Add budget';
export const PAUSE_NOTE = 'No new session starts. The session that is open goes on to its end.';
export const ASKS_TITLE = 'The coordinator asks';
export const YES_LABEL = 'Yes, once';
export const NO_LABEL = 'No';
export const WHOLE_GOAL_NOTE = "To allow a tool for the whole goal, open the goal's tools.";
export const budgetNote = (session: number) =>
  `Raises the goal's budget. One session still stops at ${formatNumber(session)}.`;

/** A tone of a state's pill: the goals' ones, and the colour of what waits for the owner. */
export type TeamTone = Tone | 'wait';
/** A tone's pill class. */
export const WAIT_PILL: Record<TeamTone, string> = { ...PILL, wait: 'status-pill--wait' };

export const TASK_WORDS: Record<string, { text: string; tone: TeamTone }> = {
  'not started': { text: 'Not started', tone: 'warn' },
  queued: { text: 'Queued', tone: 'neutral' },
  working: { text: 'Working', tone: 'info' },
  done: { text: 'Done', tone: 'ok' },
  'could not finish': { text: 'Could not finish', tone: 'warn' },
  partial_cap: { text: 'Stopped at its token cap, partial report', tone: 'warn' },
  failed: { text: 'Failed', tone: 'bad' },
  cancelled: { text: 'Cancelled', tone: 'neutral' },
};
export const taskWord = (state: string) => TASK_WORDS[state] ?? { text: state, tone: 'neutral' as TeamTone };

/** Whether nothing more comes of a task: it was dropped, or another does its work. It leaves the count of tasks done. */
export const setAside = (task: TeamTask) => task.dropped || task.replaced_by !== null;

/** A task's state in its row: one that was not started says why, one set aside after its run says so too. */
export function taskState(task: TeamTask): { text: string; tone: TeamTone } {
  const word = taskWord(task.state);
  if (setAside(task)) {
    const why = task.replaced_by !== null ? `Replaced by task ${task.replaced_by}` : 'Dropped';
    return { text: task.run_id === null ? why : `${word.text}, ${why.toLowerCase()}`, tone: 'neutral' };
  }
  if (task.not_started === 'waiting') return { text: task.pending.length ? `Waiting for ${tasksText(task.pending)}` : 'Waiting to start', tone: 'neutral' };
  if (task.not_started === 'blocked') return { text: task.blocked_by !== null ? `Blocked by task ${task.blocked_by}` : 'Could not start', tone: 'warn' };
  if (task.asked) return { text: 'Waiting for your answer', tone: 'wait' };
  return task.not_started === null ? word : { text: 'Check found a problem', tone: 'warn' };
}

export const PHASE_WORDS: Record<string, { text: string; says: string; tone: TeamTone }> = {
  planning: { text: 'Starting', says: 'The session is starting.', tone: 'info' },
  deciding: { text: 'Deciding', says: 'Deciding what comes next.', tone: 'info' },
  owner: { text: 'Waiting for you', says: 'Waiting for your answer.', tone: 'wait' },
  results: { text: 'Waiting', says: 'Waiting for results.', tone: 'neutral' },
  between: { text: 'Between steps', says: 'Its next step has not begun.', tone: 'neutral' },
  ended: { text: 'Ended', says: 'The session has ended.', tone: 'neutral' },
};
export const phaseWord = (phase: string) => PHASE_WORDS[phase] ?? { text: phase, says: phase, tone: 'neutral' as TeamTone };

/** A goal's team as a word and a colour: what waits for the owner first, then what holds it, then its state. */
export function teamWord(goal: GoalRow): { text: string; tone: TeamTone } {
  if (goal.awaiting_count) return { text: 'Waiting for you', tone: 'wait' };
  if (goal.team_held && goal.state === 'active' && goal.open_session === null) return { text: 'Held', tone: 'warn' };
  return stateWord(goal);
}

/** The line under a team's title in the list. */
export function listLine(row: TeamRow): string {
  if (row.finished_at) return `${row.ref}, finished ${fmtDay(row.finished_at)}`;
  if (!row.latest) return `${row.ref}, not started`;
  return `${row.ref}, ${membersText(row.latest.members)}`;
}
export const membersText = (n: number) => (n === 1 ? '1 member' : `${n} members`);

/** "Session 4, Nov 29" in the picker of sessions. */
export const sessionLabel = (n: number, started: string | null) => (started ? `Session ${n}, ${fmtDay(started)}` : `Session ${n}`);
export const endedText = (at: string) => `Ended ${fmtDay(at)}`;

/** A member's seat: the server takes two names that differ by case or spaces for one member. */
export const seat = (name: string) => name.trim().replace(/\s+/g, ' ').toLowerCase();

export interface Facts {
  done: number;
  given: number;
  /** Tasks left out of `given`: dropped, or replaced by another. */
  aside: number;
  members: string[];
  working: number;
}

/** Each name once, by its seat, as it was first written. */
export function distinct(names: string[]): string[] {
  const first = new Map<string, string>();
  for (const name of names) if (!first.has(seat(name))) first.set(seat(name), name);
  return [...first.values()];
}

/** The numbers of the tasks shown. A task that was not started has no member at work. */
export function factsOf(tasks: TeamTask[]): Facts {
  const members = distinct(tasks.filter((t) => t.run_id !== null).map((t) => t.member));
  const aside = tasks.filter(setAside).length;
  return {
    done: tasks.filter((t) => t.state === 'done').length,
    given: tasks.length - aside,
    aside,
    members,
    working: distinct(tasks.filter((t) => t.state === 'working').map((t) => t.member)).length,
  };
}

/** The tasks the count leaves out, "" for none. */
export const asideText = (n: number) => (n ? `${n} more dropped or replaced` : '');

/** The status sentence: what it does, the numbers, and what waits for the owner. */
export function statusSentence(answer: TeamAnswer, goal: GoalDetail): { lead: string; rest: string; waiting: string } {
  const facts = factsOf(answer.tasks);
  const parts: string[] = [];
  const shown = answer.session;
  const n = goal.awaiting_count ?? 0;
  let lead = answer.held && goal.state === 'active' ? 'Held' : stateWord(goal).text;
  if (shown?.ended_at && shown.n !== (answer.open_session ?? answer.sessions[answer.sessions.length - 1])) {
    lead = `Session ${shown.n}, ended ${fmtDay(shown.ended_at)}`; // an earlier one: the goal's state now is not its
  } else if (shown?.ended_at) {
    parts.push(`Session ${shown.n} ended ${fmtDay(shown.ended_at)}`);
  } else if (answer.coordinator?.phase === 'owner') {
    lead = n ? `Waiting for you on ${n}` : 'Waiting for you';
  }
  if (facts.given) parts.push(`${facts.done} of ${facts.given} ${facts.given === 1 ? 'task' : 'tasks'} done`);
  if (facts.aside) parts.push(asideText(facts.aside));
  if (answer.session) parts.push(`${spentPercent(answer.session.tokens, answer.limits.session_tokens)}% of the session's tokens used`);
  const saidAlready = lead.startsWith('Waiting for you on');
  return { lead, rest: parts.join(', '), waiting: n && !saidAlready ? `waiting for you on ${n}` : '' };
}

/** "96,000 of 150,000"; a run that has not reported, or was cut off, says so. */
export function tokensText(task: TeamTask): string {
  const times = task.extensions === 1 ? 'once' : task.extensions === 2 ? 'twice' : `${task.extensions} times`;
  const cap = formatNumber(task.extended_to ?? task.token_cap) + (task.extensions ? ` (extended ${times})` : '');
  const began = task.started_at !== null || task.lost_runs > 0;
  if (task.tokens === null && !began && ['not started', 'queued', 'cancelled'].includes(task.state)) return `0 of ${cap}`;
  if (task.tokens === null && task.extensions) return `not known yet of ${cap}`;
  if (task.tokens === null) return task.state === 'working' ? 'not known yet' : 'not known';
  return `${formatNumber(task.tokens)} of ${cap}`;
}

/** "Sonnet 5.6" for claude-sonnet-5-6; any other model by its id. */
export function modelText(id: string): string {
  const found = /^claude-([a-z]+)-(\d{1,2})(?:-(\d{1,2}))?(?:-\d{8})?$/.exec(id);
  if (!found) return id;
  const [, name, major, minor] = found;
  return `${name.charAt(0).toUpperCase()}${name.slice(1)} ${major}${minor ? `.${minor}` : ''}`;
}

/** "task 2" or "tasks 2, 3". */
const tasksText = (numbers: number[]) => `${numbers.length === 1 ? 'task' : 'tasks'} ${numbers.join(', ')}`;

/** Why a task was not started. */
export function notStartedText(task: TeamTask, ended: boolean): string | null {
  if (task.not_started === null) return null;
  const next = task.replaced_by !== null ? `Task ${task.replaced_by} does its work instead.` : task.dropped ? 'The coordinator dropped it.' : null;
  if (task.not_started === 'waiting') return `It waits for ${tasksText(task.after)}. ${ended ? 'The session ended first.' : 'It starts by itself when they are done.'}`;
  if (task.not_started === 'blocked') {
    const why = task.blocked_by !== null
      ? `task ${task.blocked_by}, which it waited for, did not finish`
      : 'it could no longer start as it was given, or the session ended first';
    return `It was not started: ${why}. ${next ?? 'The coordinator decides what to do instead.'}`;
  }
  if (task.not_started === 'dropped') return `It was dropped, so your request for it is withdrawn.${task.replaced_by !== null ? ` ${next}` : ''}`;
  if (task.not_started === 'found_twice') return `The check found details it does not need, twice. ${next ?? (ended ? 'It was not started.' : 'It starts only if you say so.')}`;
  return `The check found details it does not need. ${next ?? (ended ? 'It was not tried again.' : 'It may be tried once more.')}`;
}

/** The last part of a path: "given: tool-a.md". */
export const fileName = (path: string) => path.split('/').filter(Boolean).pop() ?? path;

/** What a task was given, in words: a goal's file by the name you gave it, "background.png (goal file)"; any other
 * input by the last part of its path. A goal file matches by its whole path; one taken off the goal shows its stored name. */
export function givenText(inputs: string[], attachments: GoalAttachment[] = []): string {
  const names = new Map(attachments.map((f) => [f.path, f.name]));
  return inputs.map((p) => (names.has(p) ? `${names.get(p)} (goal file)` : fileName(p))).join(', ');
}

export interface MemberRow {
  name: string;
  tone: TeamTone;
  word: string;
  says: string;
  model: string;
  may: string;
  given: string;
}

/** The members in the order they first got a task, each by its newest one. */
export function memberRows(tasks: TeamTask[], ended: boolean, attachments: GoalAttachment[] = []): MemberRow[] {
  const newest = new Map<string, TeamTask>();
  for (const task of [...tasks].filter((t) => t.run_id !== null).sort((a, b) => a.n - b.n)) newest.set(seat(task.member), task);
  return [...newest.values()].map((task) => {
    const busy = task.state === 'working' || task.state === 'queued';
    const state = taskWord(task.state);
    return {
      name: task.member,
      tone: busy ? state.tone : 'neutral',
      word: busy ? state.text : ended ? state.text : 'Free',
      says: busy ? `Task ${task.n}: ${task.title}` : `Task ${task.n}: ${state.text.toLowerCase()}.`,
      model: task.model,
      may: task.tool_labels.map((l) => l.charAt(0).toLowerCase() + l.slice(1)).join(', '),
      given: givenText(task.inputs, attachments),
    };
  });
}

// ── The log ─────────────────────────────────────────────────────────────────

/** What the log can be narrowed to, by the kinds each shows. */
export const FILTERS: { value: string; label: string; kinds: Kind[] | null }[] = [
  { value: 'all', label: 'All', kinds: null },
  { value: 'task', label: 'Tasks', kinds: ['task', 'limit'] },
  { value: 'check', label: 'Checks', kinds: ['check'] },
  { value: 'ask', label: 'Requests', kinds: ['ask_owner', 'answer'] },
  { value: 'report', label: 'Results', kinds: ['report'] },
];
export const shownMessages = (lines: TeamMessage[], filter: string) => {
  const kinds = FILTERS.find((f) => f.value === filter)?.kinds ?? null;
  return kinds === null ? lines : lines.filter((m) => kinds.includes(m.kind));
};

/** A line's text, or why it has none. */
export const lineText = (m: TeamMessage) => (m.cleared ? LINE_CLEARED_TEXT[m.kind === 'check' ? 'check' : 'other'] : m.body);

/** A line's time in the list: its clock time, with its day when that is another than the session's first. */
export const lineTime = (at: string, started: string) =>
  fmtDay(at) === fmtDay(started) ? fmtClockUtc(at).replace(' UTC', '') : fmtUtc(at).replace(' UTC', '');

// ── How the team is working ─────────────────────────────────────────────────

export const YOU = 'You';
export const COORDINATOR = 'Coordinator';

/** The rows of the picture, top to bottom: the owner, the coordinator, the members, and the check once it spoke. Each
 * name is one row, whatever a member is called. */
export function rowNames(tasks: TeamTask[], lines: TeamMessage[]): string[] {
  const rows = [YOU, COORDINATOR, ...factsOf(tasks).members];
  if (lines.some((m) => m.sender === 'Check' || m.recipient === 'Check')) rows.push('Check');
  return distinct(rows);
}
/** The row of a name, -1 for one that has none. */
export const rowOf = (rows: string[], name: string) => rows.findIndex((row) => seat(row) === seat(name));

export interface Span { from: number; now: number; to: number }

/** The time the picture covers: from the session's start to its end, or to now with a little room after it. */
export function spanOf(answer: TeamAnswer, now: number): Span | null {
  if (!answer.session) return null;
  const from = Date.parse(answer.session.started_at);
  const said = answer.messages.reduce((last, m) => Math.max(last, Date.parse(m.at)), from);
  if (answer.session.ended_at) {
    const to = Math.max(Date.parse(answer.session.ended_at), said, from + 60_000);
    return { from, now: to, to };
  }
  const until = Math.max(now, said, from + 60_000);
  return { from, now: until, to: until + (until - from) * 0.12 };
}

export interface Bar { row: string; from: number; to: number; tone: TeamTone; label: string; says: string; task: number | null }

/** The bars: the session's start and each decision on the coordinator's row, each task on its member's. A task that has
 * not begun has none. */
export function barsOf(answer: TeamAnswer, span: Span): Bar[] {
  const bars: Bar[] = [];
  const plan = answer.coordinator;
  if (plan?.planning_started_at) {
    const to = plan.planning_completed_at ? Date.parse(plan.planning_completed_at) : span.now;
    bars.push({
      row: COORDINATOR, from: Date.parse(plan.planning_started_at), to, tone: plan.planning_completed_at ? 'ok' : 'info', label: 'start',
      says: 'Started the session', task: null,
    });
  }
  for (const task of answer.tasks) {
    if (!task.started_at) continue;
    const word = taskWord(task.state);
    const to = task.completed_at ? Date.parse(task.completed_at) : span.now;
    const again = task.lost_runs > 0 ? ` ${RESTARTED_TEXT}` : '';
    bars.push({
      row: task.member, from: Date.parse(task.started_at), to: Math.max(to, Date.parse(task.started_at)), tone: word.tone,
      label: `${task.n} ${task.title}`, says: `Task ${task.n}, ${task.title}: ${word.text.toLowerCase()}.${again}`, task: task.n,
    });
  }
  return bars;
}

/** Whole steps of time for the axis, at most `most` of them. */
export function ticksOf(span: Span, most: number): number[] {
  const steps = [1, 2, 5, 10, 15, 30, 60, 120, 240, 480, 1440, 2880].map((m) => m * 60_000);
  const length = span.to - span.from;
  const step = steps.find((s) => length / s <= most) ?? Math.ceil(length / most / 86_400_000) * 86_400_000;
  const ticks: number[] = [];
  for (let at = Math.ceil(span.from / step) * step; at <= span.to; at += step) ticks.push(at);
  return ticks;
}
