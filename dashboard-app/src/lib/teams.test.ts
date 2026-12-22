import { afterEach, describe, expect, it, vi } from 'vitest';
import {
  CLEARED, COORDINATOR, FILTERS, MESSAGES_PAGE, RESTARTED_TEXT, TASK_WORDS, barsOf, cursorOf, factsOf, lineText, lineTime, listLine,
  givenText, memberRows, mergeMessages, modelText, notStartedText, readTeam, rowNames, rowOf, shownMessages, spanOf, statusSentence, teamPath, teamWord,
  taskState, ticksOf, tokensText, type TeamAnswer, type TeamMessage,
} from './teams';
import { heldText, nextSessionText } from './goals';
import { ASK, MESSAGES, TASKS, TEAM_LIMITS, TEAM_NOW, endedAnswer, notStartedAnswer, teamAnswer, teamRow, teamTask } from './testing/teamsFixtures';
import { goalDetail } from './testing/goalFixtures';

// F124: the Teams screen's words and the arithmetic of its picture. The fixtures have the fields nous/goals/team_view.py
// sends (tests/test_goal_teams_screen.py); every value is made up.

afterEach(() => vi.unstubAllGlobals());

const line = (id: number, over: Partial<TeamMessage> = {}): TeamMessage => ({ ...MESSAGES[0], id, ...over });

describe('reading a session', () => {
  it('asks for one session and for the lines after the ones at hand', () => {
    expect(teamPath('G-0012', null, 0)).toBe('/goals/G-0012/team');
    expect(teamPath('G-0012', 3, 0)).toBe('/goals/G-0012/team?session=3');
    expect(teamPath('a/b', 3, 17)).toBe('/goals/a%2Fb/team?session=3&after=17');
  });

  function answering(answers: (url: string) => Partial<TeamAnswer>) {
    const urls: string[] = [];
    vi.stubGlobal('fetch', vi.fn(async (url: string) => {
      urls.push(url);
      return new Response(JSON.stringify(teamAnswer(answers(url))), { status: 200 });
    }));
    return urls;
  }

  it('puts new lines with the known ones, each once, in the order they were said', async () => {
    const known = [line(1), line(3, { at: '2026-11-30T09:20:00+00:00' })];
    const late = line(2, { at: '2026-11-30T09:10:00+00:00' }); // copied later, said before
    const urls = answering(() => ({ messages: [late, { ...known[1], body: 'again' }] }));
    const got = await readTeam('G-0012', null, { n: 4, lines: known });
    expect(got.messages.map((m) => m.id)).toEqual([1, 2, 3]);
    expect(got.messages[2].body).toBe('again');
    expect(urls).toEqual(['/goals/G-0012/team']);
  });

  it('reads from a little before the newest line, since two lines can land in either order', () => {
    expect(cursorOf([])).toBe(0);
    expect(cursorOf(Array.from({ length: 20 }, (_, i) => line(i + 1)))).toBe(0);
    expect(cursorOf(Array.from({ length: 40 }, (_, i) => line(40 - i)))).toBe(20);
  });

  it('starts from none when another session opened meanwhile', async () => {
    const urls = answering((url) => ({ session: { ...teamAnswer().session!, n: 5 }, messages: url.includes('after') ? [] : [line(900)] }));
    const known = Array.from({ length: 30 }, (_, i) => line(i + 1));
    const got = await readTeam('G-0012', null, { n: 4, lines: known });
    expect(got.messages.map((m) => m.id)).toEqual([900]);
    expect(urls).toEqual(['/goals/G-0012/team?after=10', '/goals/G-0012/team?session=5']);
  });

  it('reads a long log page by page', async () => {
    const pages = [Array.from({ length: MESSAGES_PAGE }, (_, i) => line(i + 1)), [line(MESSAGES_PAGE + 1)]];
    const urls = answering(() => ({ messages: pages.shift() ?? [] }));
    const got = await readTeam('G-0012', null, { n: null, lines: [] });
    expect(got.messages).toHaveLength(MESSAGES_PAGE + 1);
    expect(urls[1]).toBe(`/goals/G-0012/team?session=4&after=${MESSAGES_PAGE}&only=messages`);
  });

  it('sorts by the time, then by the id', () => {
    const at = '2026-11-30T09:20:00+00:00';
    expect(mergeMessages([line(9, { at })], [line(8, { at }), line(10)]).map((m) => m.id)).toEqual([10, 8, 9]);
  });
});

describe('words', () => {
  it('says what waits for the owner first, then what holds it, then the state', () => {
    expect(teamWord(teamRow({ awaiting_count: 2, team_held: 'teams are off' }))).toEqual({ text: 'Waiting for you', tone: 'wait' });
    expect(teamWord(teamRow({ team_held: 'teams are off', open_session: null }))).toEqual({ text: 'Held', tone: 'warn' });
    expect(teamWord(teamRow({ team_held: 'teams are off' })).text).toBe('Working'); // its open session goes on
    expect(teamWord(teamRow({ team_held: 'teams are off', state: 'paused', pause_reason: 'owner' })).text).toBe('Paused by you');
    expect(teamWord(teamRow()).text).toBe('Working');
    expect(teamWord(teamRow({ state: 'done', open_session: null })).text).toBe('Done');
  });

  it('says why no session starts in place of "due now" (Goals screen)', () => {
    const due = teamRow({ open_session: null, next_wake_at: '2026-11-30T09:00:00+00:00' });
    expect(nextSessionText(due, TEAM_NOW)).toBe('Next session due now');
    expect(nextSessionText({ ...due, team_held: 'teams are off' }, TEAM_NOW)).toBe('No session starts: teams are off');
    expect(nextSessionText({ ...due, team_held: 'teams are off', state: 'paused' }, TEAM_NOW)).toBe('');
    expect(heldText('Teams are off.')).toBe('No session starts: teams are off');
    expect(heldText('it is quiet hours')).toBe('No session starts: it is quiet hours');
  });

  it('a line of the list', () => {
    expect(listLine(teamRow())).toBe('G-0012, 3 members');
    expect(listLine(teamRow({ latest: { ...teamRow().latest!, members: 1 } }))).toBe('G-0012, 1 member');
    expect(listLine(teamRow({ latest: null }))).toBe('G-0012, not started');
    expect(listLine(teamRow({ finished_at: '2026-11-27T18:12:00+00:00' }))).toBe('G-0012, finished Nov 27');
  });

  it('the status sentence', () => {
    const goal = goalDetail({ ...teamRow() });
    expect(statusSentence(teamAnswer(), goal)).toEqual({ lead: 'Working', rest: "3 of 6 tasks done, 41% of the session's tokens used", waiting: '' });
    expect(statusSentence(teamAnswer(), { ...goal, awaiting_count: 1 })).toMatchObject({ lead: 'Working', waiting: 'waiting for you on 1' });
    expect(statusSentence(notStartedAnswer(), { ...goal, open_session: null })).toMatchObject({ rest: '', waiting: '' });
    expect(statusSentence(teamAnswer({ tasks: [teamTask()] }), goal).rest).toContain('1 of 1 task done');
    const held = { ...goal, open_session: null };
    expect(statusSentence(notStartedAnswer({ held: 'it is quiet hours' }), held).lead).toBe('Held');
    const ended = statusSentence(endedAnswer(), { ...goal, open_session: null });
    expect(ended.lead).toBe('Waiting for its next session');
    expect(ended.rest).toMatch(/^Session 4 ended Nov 30, 3 of 3 tasks done/);
    // An earlier session, while a later one works or after a later one: its own words, not the goal's state now.
    const earlier = { ...endedAnswer().session!, n: 3 };
    expect(statusSentence(endedAnswer({ session: earlier, open_session: 4 }), goal).lead).toBe('Session 3, ended Nov 30');
    expect(statusSentence(endedAnswer({ session: earlier }), { ...goal, open_session: null }).lead).toBe('Session 3, ended Nov 30');
    const asks = teamAnswer({ coordinator: { ...teamAnswer().coordinator!, phase: 'owner' } });
    expect(statusSentence(asks, { ...goal, awaiting_count: 1 })).toMatchObject({ lead: 'Waiting for you on 1', waiting: '' }); // said once
    expect(statusSentence(asks, { ...goal, awaiting_count: null }).lead).toBe('Waiting for you');
  });

  it('tokens of a task', () => {
    expect(tokensText(teamTask())).toBe('96,000 of 150,000');
    expect(tokensText(teamTask({ tokens: null, state: 'working' }))).toBe('not known yet');
    expect(tokensText(teamTask({ tokens: null, state: 'failed', lost_runs: 2 }))).toBe('not known');
    for (const state of ['queued', 'not started', 'cancelled']) {
      expect(tokensText(teamTask({ tokens: null, state, started_at: null })), state).toBe('0 of 150,000');
    }
    expect(tokensText(teamTask({ tokens: null, state: 'queued', started_at: null, lost_runs: 1 }))).toBe('not known'); // cut off, queued again
    expect(tokensText(teamTask({ tokens: null, state: 'cancelled' }))).toBe('not known'); // it had begun
  });

  it('a model by its name, and any other id as it is', () => {
    expect(modelText('claude-sonnet-5-5')).toBe('Sonnet 5.5');
    expect(modelText('claude-opus-5-5-20261001')).toBe('Opus 5.5');
    expect(modelText('claude-fable-6')).toBe('Fable 6');
    for (const id of ['gpt-x', 'claude-background', 'CLAUDE-opus-5-5', 'claude-opus-5-5-extra']) expect(modelText(id)).toBe(id);
  });

  it("a task's state says why it was not started", () => {
    const off = teamTask({ state: 'not started', run_id: null, not_started: 'waiting', after: [2, 6], pending: [6] });
    expect(taskState(teamTask())).toEqual({ text: 'Done', tone: 'ok' });
    expect(taskState(off)).toEqual({ text: 'Waiting for task 6', tone: 'neutral' });
    expect(taskState({ ...off, pending: [2, 6] }).text).toBe('Waiting for tasks 2, 6');
    expect(taskState({ ...off, pending: [] }).text).toBe('Waiting to start');
    expect(taskState({ ...off, not_started: 'blocked', blocked_by: 1 })).toEqual({ text: 'Blocked by task 1', tone: 'warn' });
    expect(taskState({ ...off, not_started: 'blocked' })).toEqual({ text: 'Could not start', tone: 'warn' });
    expect(taskState({ ...off, not_started: 'blocked', blocked_by: 1, replaced_by: 7 })).toEqual({ text: 'Replaced by task 7', tone: 'neutral' });
    expect(taskState({ ...off, not_started: 'blocked', blocked_by: 1, dropped: true }).text).toBe('Dropped');
    expect(taskState({ ...off, not_started: 'dropped', dropped: true })).toEqual({ text: 'Dropped', tone: 'neutral' });
    expect(taskState({ ...off, not_started: 'found' })).toEqual({ text: 'Check found a problem', tone: 'warn' });
    expect(taskState({ ...off, not_started: 'found_twice' }).text).toBe('Check found a problem');
    expect(taskState({ ...off, not_started: 'found_twice', asked: true })).toEqual({ text: 'Waiting for your answer', tone: 'wait' });
    const failed = teamTask({ state: 'failed', dropped: true });
    expect(taskState(failed)).toEqual({ text: 'Failed, dropped', tone: 'neutral' });
    expect(taskState({ ...failed, replaced_by: 7 }).text).toBe('Failed, replaced by task 7');
  });

  it('a task that was dropped or replaced leaves the count, which says so', () => {
    const goal = goalDetail({ ...teamRow() });
    const off = { state: 'not started', run_id: null } as const;
    const tasks = [teamTask(), teamTask({ n: 2, state: 'failed', dropped: true }), teamTask({ n: 3, ...off, not_started: 'blocked', replaced_by: 4 }), teamTask({ n: 4, state: 'working' })];
    expect(factsOf(tasks)).toMatchObject({ done: 1, given: 2, aside: 2 });
    expect(statusSentence(teamAnswer({ tasks }), goal).rest).toMatch(/^1 of 2 tasks done, 2 more dropped or replaced, 41%/);
  });

  it('the opened row says why a task was not started, and what became of it', () => {
    const found = teamTask({ state: 'not started', not_started: 'found' });
    expect(notStartedText(found, false)).toContain('once more');
    expect(notStartedText(found, true)).toBe('The check found details it does not need. It was not tried again.');
    expect(notStartedText({ ...found, replaced_by: 7 }, false)).toBe('The check found details it does not need. Task 7 does its work instead.');
    expect(notStartedText({ ...found, not_started: 'found_twice' }, false)).toContain('It starts only if you say so.');
    expect(notStartedText({ ...found, not_started: 'found_twice' }, true)).toContain('It was not started.');
    expect(notStartedText({ ...found, not_started: 'dropped', dropped: true }, false)).toBe('It was dropped, so your request for it is withdrawn.');
    expect(notStartedText(teamTask(), false)).toBeNull();
    expect(notStartedText({ ...found, not_started: 'waiting', after: [2, 3] }, false)).toBe('It waits for tasks 2, 3. It starts by itself when they are done.');
    const blocked = { ...found, not_started: 'blocked' as const };
    expect(notStartedText({ ...blocked, blocked_by: 1 }, false)).toBe('It was not started: task 1, which it waited for, did not finish. The coordinator decides what to do instead.');
    expect(notStartedText({ ...blocked, blocked_by: 1, dropped: true }, false)).toMatch(/The coordinator dropped it\.$/);
    expect(notStartedText(blocked, false)).toContain('it could no longer start as it was given, or the session ended first');
  });

  it('a text that was removed says when', () => {
    expect(lineText(line(1, { body: '', cleared: true, kind: 'check' }))).toBe('Text removed after 14 days.');
    expect(lineText(line(1, { body: '', cleared: true, kind: 'report' }))).toBe('Text removed after 90 days.');
    expect(lineText(line(1, { body: 'x' }))).toBe('x');
    expect(CLEARED).toBe('Removed after 90 days.');
  });

  it("a line's time: the clock, with the day when it is another one", () => {
    expect(lineTime('2026-11-30T09:51:00+00:00', '2026-11-30T09:04:00+00:00')).toBe('09:51');
    expect(lineTime('2026-12-01T00:10:00+00:00', '2026-11-30T23:50:00+00:00')).toBe('Dec 1 00:10');
  });
});

describe('members and filters', () => {
  it('counts the members that were given a task, and the ones at work', () => {
    expect(factsOf(TASKS)).toEqual({ done: 3, given: 6, aside: 0, members: ['Researcher 1', 'Researcher 2', 'Writer'], working: 1 });
    expect(factsOf([teamTask({ run_id: null, state: 'not started' })]).members).toEqual([]);
    const twice = [teamTask({ member: 'Researcher 1', state: 'working' }), teamTask({ n: 2, member: 'researcher  1', state: 'working' })];
    expect(factsOf(twice)).toMatchObject({ members: ['Researcher 1'], working: 1 });
    expect(memberRows(twice, false)).toHaveLength(1);
  });

  it('shows each member by its newest task', () => {
    const rows = memberRows(TASKS, false);
    expect(rows.map((r) => [r.name, r.word, r.says])).toEqual([
      ['Researcher 1', 'Working', "Task 5: Find this year's prices"],
      ['Researcher 2', 'Free', 'Task 2: done.'],
      ['Writer', 'Free', 'Task 3: done.'],
    ]);
    expect(rows[2]).toMatchObject({ may: 'read files, write files', given: 'tool-a.md, tools-b-c.md' });
    expect(memberRows(TASKS, true).map((r) => r.word)).toEqual(['Working', 'Done', 'Done']);
  });

  it("names a goal's file by the name you gave it, and any other input by its last part", () => {
    const file = { id: 'a1', name: 'background.png', media_type: 'image/png', bytes: 10, path: 'goals/g1/attachments/0123456789abcdef.png', added_at: '2026-12-09T10:00:00Z' };
    const inputs = ['notes/tool-a.md', file.path, 'goals/g2/attachments/0123456789abcdef.png'];
    // the order holds, and a stored name in another folder is not the goal's file
    expect(givenText(inputs, [file])).toBe('tool-a.md, background.png (goal file), 0123456789abcdef.png');
    expect(givenText(inputs)).toBe('tool-a.md, 0123456789abcdef.png, 0123456789abcdef.png');
    expect(givenText([], [file])).toBe('');
    const given = teamTask({ inputs: [file.path], run_id: 'r1' });
    expect(memberRows([given], false, [file])[0].given).toBe('background.png (goal file)');
  });

  it('every kind of line is under one filter or under All alone', () => {
    const kinds = FILTERS.flatMap((f) => f.kinds ?? []);
    expect(new Set(kinds).size).toBe(kinds.length);
    expect(['goal', 'note'].filter((k) => kinds.includes(k as never))).toEqual([]);
    expect(shownMessages(MESSAGES, 'report')).toHaveLength(5);
    expect(shownMessages([...MESSAGES, ASK], 'ask')).toEqual([ASK]);
    expect(shownMessages(MESSAGES, 'all')).toBe(MESSAGES);
    expect(shownMessages(MESSAGES, 'task').some((m) => m.kind === 'limit')).toBe(true);
  });
});

describe('the picture', () => {
  it('has a row for the owner, the coordinator, each member, and the check once it spoke', () => {
    expect(rowNames(TASKS, MESSAGES)).toEqual(['You', 'Coordinator', 'Researcher 1', 'Researcher 2', 'Writer', 'Check']);
    expect(rowNames([], [])).toEqual(['You', 'Coordinator']);
    for (const member of ['Check', 'check', 'You', 'COORDINATOR']) {
      const rows = rowNames([teamTask({ member })], MESSAGES);
      expect(new Set(rows.map((r) => r.toLowerCase())).size, member).toBe(rows.length);
      expect(rowOf(rows, member)).toBeGreaterThanOrEqual(0);
    }
    expect(rowOf(['You'], 'Nous')).toBe(-1);
  });

  it('covers an open session to now with room after it, and an ended one to its end', () => {
    const open = spanOf(teamAnswer(), TEAM_NOW)!;
    expect(open.now).toBe(TEAM_NOW);
    expect(open.to).toBeGreaterThan(TEAM_NOW);
    const ended = spanOf(endedAnswer(), TEAM_NOW)!;
    expect([ended.now, ended.to]).toEqual([Date.parse('2026-11-30T09:47:00Z'), Date.parse('2026-11-30T09:47:00Z')]);
    expect(spanOf(notStartedAnswer(), TEAM_NOW)).toBeNull();
    const clockBehind = spanOf(teamAnswer(), Date.parse('2026-11-30T09:00:00Z'))!;
    expect(clockBehind.now).toBe(Date.parse('2026-11-30T09:51:00Z')); // never before what was said
  });

  it('draws the planning, the tasks that have begun, and a task at work to now', () => {
    const span = spanOf(teamAnswer(), TEAM_NOW)!;
    const bars = barsOf(teamAnswer(), span);
    expect(bars[0]).toMatchObject({ row: COORDINATOR, label: 'start', tone: 'ok', task: null });
    expect(bars.filter((b) => b.task !== null).map((b) => b.task)).toEqual([1, 2, 3, 4, 5]);
    const working = bars.find((b) => b.task === 5)!;
    expect([working.to, working.tone]).toEqual([TEAM_NOW, 'info']);
    expect(bars.find((b) => b.task === 4)!.says).toBe(`Task 4, Check the claims: failed. ${RESTARTED_TEXT}`);
    expect(TASK_WORDS.partial_cap.text).toContain('partial report');
    expect(tokensText(teamTask({ tokens: 412000, extended_to: 450000, extensions: 2 }))).toBe('412,000 of 450,000 (extended twice)');
  });

  it('a planning that has not ended runs to now', () => {
    const answer = teamAnswer();
    answer.coordinator = { ...answer.coordinator!, planning_completed_at: null };
    const span = spanOf(answer, TEAM_NOW)!;
    expect(barsOf(answer, span)[0]).toMatchObject({ to: TEAM_NOW, tone: 'info' });
    answer.coordinator = { ...answer.coordinator, planning_started_at: null };
    expect(barsOf(answer, span).some((b) => b.label === 'start')).toBe(false);
  });

  it('marks whole steps of time, as many as fit', () => {
    const from = Date.parse('2026-11-30T09:04:00Z');
    const hour = { from, now: from + 3_600_000, to: from + 3_600_000 };
    expect(ticksOf(hour, 4).map((t) => new Date(t).toISOString().slice(11, 16))).toEqual(['09:15', '09:30', '09:45', '10:00']);
    const weeks = { from, now: from, to: from + 60 * 86_400_000 };
    expect(ticksOf(weeks, 6).length).toBeLessThanOrEqual(7);
  });

  it('the numbers of a team are the ones it was made with', () => {
    expect(teamAnswer().limits).toEqual(TEAM_LIMITS);
  });
});
