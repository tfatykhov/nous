// What GET /autonomy/sandbox answers, in the shapes nous/api/autonomy_routes.py and nous/autonomy/sandbox_files.py send
// (tests/test_sandbox_settings.py holds the two equal). Names are invented.

import type { EntryRow } from '../autonomy_settings';
import type { SandboxAnswer } from '../sandbox_settings';

const row = (over: Pick<EntryRow, 'key' | 'label' | 'description' | 'kind' | 'value' | 'default'> & Partial<EntryRow>): EntryRow => ({
  values: [], source: 'default', applies: 'Within a minute.', refused_now: [], last_change: null, ...over,
});

export const sandboxModeRow = (over: Partial<EntryRow> = {}): EntryRow => row({
  key: 'box_mode', label: 'Use the sandbox',
  description: "A separate container in which the team of one goal runs commands, with a folder of its own. It holds none of Nous's files, data or keys, but for the input files a task is given.",
  kind: 'switch', values: ['off', 'on'], value: 'off', default: 'off', ...over,
});
export const sandboxGoalRow = (over: Partial<EntryRow> = {}): EntryRow => row({
  key: 'box_goal', label: 'Goal',
  description: 'The one goal whose team uses the sandbox: a draft or an active one with a team. The folder belongs to the first goal you pick, and its files stay when the goal ends.',
  kind: 'goal', value: '', default: '', ...over,
});
export const homeRow = (over: Partial<EntryRow> = {}): EntryRow => row({
  key: 'box_home_mode', label: 'Home network',
  description: 'Open: a command reaches the devices of your home network. The server itself and its other networks are always closed.',
  kind: 'switch', values: ['open', 'closed'], value: 'open', default: 'open', ...over,
});
export const repositoriesRow = (over: Partial<EntryRow> = {}): EntryRow => row({
  key: 'box_repositories', label: 'Repositories',
  description: "The repositories a command may read and push to with the server's key. A push can only make a new branch under nous-box/. Others can be read as anyone can.",
  kind: 'list', value: [], default: [], ...over,
});

export const sandboxAnswer = (over: Partial<SandboxAnswer> = {}): SandboxAnswer => ({
  enabled: true, loaded: true,
  entries: [sandboxModeRow(), sandboxGoalRow(), homeRow(), repositoriesRow()],
  goals: [
    { ref: 'G-0012', title: 'Map the snow depth', state: 'active' },
    { ref: 'G-0011', title: 'Read the old logs', state: 'draft' },
  ],
  status: { tone: 'off', text: 'Off. No command can run.', since: null },
  ...over,
});
