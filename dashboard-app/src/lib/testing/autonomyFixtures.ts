// Test-only: answers of the /autonomy routes (nous/api/autonomy_routes.py) in their real shape, with made-up values.
import type { Change, EntriesAnswer, EntryRow, LimitRow, LimitsAnswer, Place, ToolRow, ToolsAnswer } from '../autonomy_settings';

export function limitRow(over: Partial<LimitRow> = {}): LimitRow {
  return {
    key: 'subtask_tool_call_limit',
    label: 'Tool calls per background task',
    unit: 'tool calls',
    low: 1,
    high: 200,
    value: 50,
    host_value: 50,
    baseline: 50,
    source: 'host',
    ceiling: null,
    description:
      'How many tool calls one run of a background task may make: a spawned task, a workflow step, a scheduled task, a companion action, or one decision in a chain. Heartbeat triage, heartbeat checks and their callbacks and workflow summaries are not limited by it.',
    applies: 'From the next task that starts.',
    last_change: null,
    ...over,
  };
}

export const TURNS = (over: Partial<LimitRow> = {}) =>
  limitRow({
    key: 'max_turns',
    label: 'Rounds of tool use per turn',
    unit: 'rounds',
    low: 5,
    high: 1000,
    value: 600,
    host_value: 600,
    baseline: 600,
    description:
      'How many rounds of tool calls one turn may take before Nous must answer, in chat and in background work alike.',
    applies: 'From the next turn.',
    ...over,
  });

export function limitsAnswer(rows: LimitRow[] = [TURNS(), limitRow()], over: Partial<LimitsAnswer> = {}): LimitsAnswer {
  return { enabled: true, loaded: true, tool_guard: true, ceilings_set: false, limits: rows, ...over };
}

export const NOT_LOADED_MESSAGE =
  "The saved settings could not be read; background work and a tap on a companion card are held from tools until they can. Every limit is the server's own value until then.";

export function change(over: Partial<Change> = {}): Change {
  return {
    id: 7,
    key: 'subtask_tool_call_limit',
    label: 'Tool calls per background task',
    tool: null,
    old: null,
    new: 80,
    actor: 'proxy',
    at: '2026-11-16T14:31:00+00:00',
    ...over,
  };
}

export function switchRow(over: Partial<EntryRow> = {}): EntryRow {
  return {
    key: 'owner_sends_mode',
    label: 'Send files and mail to me without asking',
    description:
      'Background work sends a file from its workspace to your chat, or mail to your own addresses, without a proposal to approve. Other recipients still need approval, which can be automatic.',
    kind: 'switch',
    values: ['off', 'on'],
    value: 'off',
    default: 'off',
    source: 'default',
    applies: 'At once, for the next call.',
    refused_now: [],
    last_change: null,
    ...over,
  };
}

export function addressesRow(over: Partial<EntryRow> = {}): EntryRow {
  return {
    key: 'owner_addresses',
    label: 'My addresses',
    description: 'Addresses that can receive mail without a proposal. Other mail follows your approval settings.',
    kind: 'list',
    values: [],
    value: [],
    default: [],
    source: 'default',
    applies: 'At once, for the next call.',
    refused_now: [],
    last_change: null,
    ...over,
  };
}

export function checksRow(over: Partial<EntryRow> = {}): EntryRow {
  return switchRow({
    key: 'request_checks_mode',
    label: 'Check that a request can run before asking me',
    description:
      'A proposed call that could not run goes back to Nous instead of to you: an argument the tool does not take, a time it cannot read, a file that is not there. A proposed schedule also says what its runs may do.',
    applies: 'At once, for the next proposal.',
    ...over,
  });
}

export function entriesAnswer(rows: EntryRow[] = [switchRow(), addressesRow(), checksRow()], over: Partial<EntriesAnswer> = {}): EntriesAnswer {
  return { enabled: true, loaded: true, entries: rows, ...over };
}

export const SWITCH_SENTENCE =
  'Background work may then send files to your chat and mail to your own addresses without asking you first.';

export const PLACES: Place[] = [
  { key: 'chain_decisions', words: 'Chain decisions' },
  { key: 'chain_work', words: 'Work in a chain' },
  { key: 'tasks', words: 'Background tasks' },
  { key: 'workflow_steps', words: 'Workflow steps' },
  { key: 'schedules', words: 'Scheduled tasks' },
  { key: 'checks', words: 'Heartbeat checks' },
  { key: 'triage', words: 'Heartbeat triage' },
];

/** The places the owner's Not allowed holds, as the server lists them (nous/autonomy/tool_guard.places). */
export const HELD_IN = [
  'background tasks',
  'workflow steps',
  'scheduled tasks',
  'chain decisions',
  'heartbeat checks',
  'heartbeat check callbacks',
  'heartbeat triage',
  'workflow summaries',
  'other background turns',
  'a chat or MCP turn in a session background work started',
];
/** Where Not allowed does not apply, as the server lists it. */
export const NOT_HELD = [
  'chat in an ordinary session',
  'an MCP call from another agent in an ordinary session',
  'a tap on a companion card',
  'an action you approved',
];
/** Where a tool the server locks is held beyond Not allowed, as the server lists it. */
export const LOCKED_ALSO_IN = ['a tap on a companion card', 'an action you approved'];

export function toolRow(over: Partial<ToolRow> = {}): ToolRow {
  return {
    name: 'web_search',
    summary: 'Search the web.',
    registered: true,
    group: 'reading',
    classes: ['Reads only', 'Brings in outside text'],
    setting: 'allowed',
    source: 'default',
    locked: false,
    not_offered: [],
    calls_30d: null,
    last_call: null,
    ...over,
  };
}

export function toolsAnswer(tools: ToolRow[], over: Partial<ToolsAnswer> = {}): ToolsAnswer {
  return {
    enabled: true,
    loaded: true,
    recorded: false,
    held_in: HELD_IN,
    not_held: NOT_HELD,
    locked_also_in: LOCKED_ALSO_IN,
    locks_set: false,
    places: PLACES,
    tools,
    ...over,
  };
}
