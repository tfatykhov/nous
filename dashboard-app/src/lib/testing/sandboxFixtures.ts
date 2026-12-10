// What GET /autonomy/sandbox answers, in the shapes nous/api/autonomy_routes.py and nous/autonomy/sandbox_files.py send
// (tests/test_sandbox_settings.py holds the two equal). Names are invented.

import type { EntryRow } from '../autonomy_settings';
import type { GoalSandbox, SandboxWords } from '../goals';
import type { SandboxAnswer } from '../sandbox_settings';

const row = (over: Pick<EntryRow, 'key' | 'label' | 'description' | 'kind' | 'value' | 'default'> & Partial<EntryRow>): EntryRow => ({
  values: [], source: 'default', applies: 'Within a minute.', refused_now: [], last_change: null, ...over,
});

export const sandboxModeRow = (over: Partial<EntryRow> = {}): EntryRow => row({
  key: 'box_mode', label: 'Use the sandbox',
  description: "Separate containers in which the teams of the goals you allow run commands, each goal with a folder of its own. They hold none of Nous's files, data or keys, but for the input files a task is given.",
  kind: 'switch', values: ['off', 'on'], value: 'off', default: 'off', ...over,
});
export const homeRow = (over: Partial<EntryRow> = {}): EntryRow => row({
  key: 'box_home_mode', label: 'Home network',
  description: 'Open: a command reaches the devices of your home network, unless it is closed for its goal. Closed: for every goal. The server itself and its other networks are always closed.',
  kind: 'switch', values: ['open', 'closed'], value: 'open', default: 'open', ...over,
});
export const sandboxAnswer = (over: Partial<SandboxAnswer> = {}): SandboxAnswer => ({
  enabled: true, loaded: true,
  entries: [sandboxModeRow(), homeRow()],
  goals: [
    { ref: 'G-0012', title: 'Map the snow depth', state: 'active', home_open: true, repositories: 2, running: true, last_snapshot: '2026-11-30T09:31:00+00:00', no_snapshot: null },
    { ref: 'G-0011', title: 'Read the old logs', state: 'draft', home_open: false, repositories: 0, running: false, last_snapshot: null, no_snapshot: null },
  ],
  status: { tone: 'off', text: 'Off. No command can run.', since: null },
  ...over,
});

/** GET /goals/options `team.sandbox` (nous/api/goal_routes.py). */
export const SANDBOX_WORDS: SandboxWords = {
  installed: true, on: true, label: 'Its team may use the sandbox',
  says: 'The team may run any command in the sandbox without asking you. A command reaches the internet and, while the home network is open, the devices in it.',
};
/** A goal's detail `sandbox`. */
export const goalSandbox = (over: Partial<GoalSandbox> = {}): GoalSandbox => ({
  ...SANDBOX_WORDS, allowed: false, home_open: true, repositories: [], merge: [], make_repositories: null, make_default: true, made: [],
  account: null, can_edit: true, ...over,
});
