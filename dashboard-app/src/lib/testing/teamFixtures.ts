// What GET /autonomy/team and GET /autonomy/team/roles/{id} answer, in the shapes nous/api/autonomy_routes.py and
// nous/autonomy/team.py send (tests/test_worker_options_store.py holds the two equal). Names are invented.

import type { MemberTypes, ModelRow, RoleRow, RoleText, TeamAnswer, TeamRow, ToolChoice, ToolSets } from '../team_settings';

const row = (over: Partial<TeamRow> & Pick<TeamRow, 'key' | 'label' | 'description' | 'kind' | 'value' | 'default'>): TeamRow => ({
  values: [], source: 'default', applies: 'At once, for tasks made after the change.', refused_now: [], last_change: null, ...over,
});

export const modeRow = (over: Partial<TeamRow> = {}): TeamRow => row({
  key: 'worker_options_mode', label: 'Give each task a role, a model and its own tools',
  description: 'A task may be given a skill as its role, a model of your list, and a list of the only tools it gets.',
  kind: 'switch', values: ['off', 'on'], value: 'off', default: 'off', ...over,
});
export const modelsRow = (over: Partial<TeamRow> = {}): TeamRow => row({
  key: 'worker_models', label: 'Models for tasks', description: 'The models a task may ask for.', kind: 'choice',
  value: [], default: [], ...over,
});
export const STARTING_SETS: ToolSets = {
  research: ['cache_retrieve', 'web_fetch', 'web_search'],
  memory: ['list_decisions', 'read_file', 'recall_deep'],
  writing: ['cache_retrieve', 'read_file', 'write_file'],
  coding: ['read_file', 'write_file'],
};
export const setsRow = (over: Partial<TeamRow> = {}): TeamRow => row({
  key: 'worker_tool_sets', label: 'Tool sets',
  description: 'Named lists of tools a task can be given. One list cannot both read private things (memory, files) and send things out (the web). A tool that does both, such as sending mail or a file, is in no list: a task\'s result reaches you as before.',
  kind: 'sets', value: STARTING_SETS, default: STARTING_SETS, ...over,
});
export const rolesRow = (over: Partial<TeamRow> = {}): TeamRow => row({
  key: 'worker_personas', label: 'Roles',
  description: 'The skills a task can be given as its role, each at the version you approved. A changed skill keeps the approved version until you approve the new one. A task already made keeps the version it was given, also after you stop using the role.', kind: 'roles',
  value: {}, default: {}, ...over,
});
export const SCOUT: MemberTypes = {
  scout: { about: 'Finds and reads pages on the web.', tools: ['web_fetch', 'web_search'], model: 'claude-sonnet-5-5' },
};
/** The types that come with Nous (GET /autonomy/team `builtin_types`). */
export const BUILTIN_TYPES: MemberTypes = {
  researcher: { about: 'Finds and reads sources on the web.', tools: ['web_fetch', 'web_search'] },
  builder: { about: 'Writes and runs code in the sandbox.', tools: ['box_run', 'write_file'] },
};
export const typesRow = (over: Partial<TeamRow> = {}): TeamRow => row({
  key: 'worker_member_types', label: 'Member types',
  description: 'Named kinds of member a coordinator can ask for: what each does, its tools, and its role and model.', kind: 'types',
  value: SCOUT, default: {}, ...over,
});

export const coordinatorRow = (over: Partial<TeamRow> = {}): TeamRow => row({
  key: 'coordinator_mode', label: 'Use a coordinator and a team for goals',
  description: 'A goal made with a team has a coordinator, which plans, gives each member a task of its own and reads what they report. Off: no new team starts. A team that is working finishes.',
  kind: 'switch', values: ['off', 'on'], value: 'off', default: 'off', applies: 'At once, for the next session of a goal. A session that is open goes on as it started.', ...over,
});
export const checkRow = (over: Partial<TeamRow> = {}): TeamRow => row({
  key: 'brief_check_mode', label: 'Before a member that can go online gets its task',
  description: 'A member that can go online could carry there what its task tells it. The check is one more model call that looks for details in the brief that the task does not need.',
  kind: 'switch', values: ['refuse', 'check', 'skip'], value: 'refuse', default: 'refuse', applies: 'At once, for the next task the coordinator gives out.', ...over,
});
export const checkModelRow = (over: Partial<TeamRow> = {}): TeamRow => row({
  key: 'brief_check_model', label: 'Model of the check', description: 'Claude models only: a brief is never sent to another company to be checked.',
  kind: 'switch', values: ['claude-sonnet-5-5', 'claude-opus-5-5', 'claude-haiku-5-5'], value: 'claude-haiku-5-5', default: 'claude-haiku-5-5',
  applies: 'At once, for the next check.', ...over,
});
export const fileModelRow = (over: Partial<TeamRow> = {}): TeamRow => row({
  key: 'file_analysis_model', label: 'Model that reads files',
  description: 'When Nous asks a question about a file in its workspace, this model reads the file and answers.',
  kind: 'switch', values: ['claude-sonnet-5-5', 'claude-opus-5-5', 'claude-haiku-5-5'], value: 'claude-haiku-5-5', default: 'claude-haiku-5-5',
  applies: 'At once, for the next file.', ...over,
});

export const readOnlyRow = (over: Partial<TeamRow> = {}): TeamRow => row({
  key: 'team_read_only_tools', label: 'Connected tools that only read',
  description: "While a step of a team's plan waits for another, a call of a connected service is held, reads included.",
  kind: 'list', value: [], default: [], applies: 'At once, for the next call.', ...over,
});
/** One of the owner's three lists of team permissions (private skills, public facts, shareable folders). */
export const listRow = (key: string, label: string, over: Partial<TeamRow> = {}): TeamRow => row({
  key, label, description: `What ${label} holds.`, kind: 'list', value: [], default: [], applies: 'At once, for the next use.', ...over,
});

export const MODELS: ModelRow[] = [
  { id: 'claude-sonnet-5-5', note: 'Research, summaries, routine work.', configured: true },
  { id: 'claude-opus-5-5', note: 'Strongest: hard reasoning, long synthesis, review. Slowest and costliest.', configured: true },
  { id: 'claude-haiku-5-5', note: 'Fastest and cheapest: lookups, extraction, simple summaries.', configured: false },
];
const tool = (name: string, label: string, reads_private = false, sends_out = false, member = true, sandbox = false): ToolChoice => ({
  name, label, reads_private, sends_out, member, sandbox,
});
export const TOOLS: ToolChoice[] = [
  tool('list_tasks', 'List tasks and their results', true, false, false),
  tool('web_fetch', 'Read a web page', false, true),
  tool('cache_retrieve', 'Read back a long result'),
  tool('list_decisions', 'Read decisions', true),
  tool('read_file', 'Read files', true),
  tool('recall_deep', 'Read memory', true),
  tool('web_search', 'Search the web', false, true),
  tool('browser_task', 'Use a website in a browser', false, true),
  tool('write_file', 'Write files'),
  tool('box_run', 'Run a program in the sandbox', false, false, true, true),
];
const id = (n: number) => `00000000-0000-0000-0000-00000000000${n}`;
export const READER = id(1);
export const CRITIC = id(2);
export const WRITER = id(3);
export const role = (over: Partial<RoleRow> = {}): RoleRow => ({
  id: READER, name: 'snow-reader', description: 'Compares two snow reports and says what they agree on.', version: 1,
  approved_version: null, problem: null, ...over,
});
export const roleText = (over: Partial<RoleText> = {}): RoleText => ({
  enabled: true, id: READER, name: 'snow-reader', version: 1, text: 'Read two reports.\nCompare them.', approved_version: null,
  approved_text: null, ...over,
});
// The team review gate's two entries (nous/autonomy/registry.py): a boolean switch with no words, and the reviewer's model.
export const reviewRow = (over: Partial<TeamRow> = {}): TeamRow => row({
  key: 'goal_review_enabled', label: "Review a team's work before its goal is marked done",
  description: "A reviewer that did not do the work checks what a team made against what the goal asks for, before the team's lead delivers it and says the goal is done.",
  kind: 'switch', values: [], value: true, default: true, applies: "At once, from the next time a team's goal is about to be marked done.", ...over,
});
export const reviewModelRow = (over: Partial<TeamRow> = {}): TeamRow => row({
  key: 'goal_review_model', label: 'Model of the review', description: "The model that reviews a team's work: automatic, or one Claude model of your list.",
  kind: 'switch', values: ['auto', 'claude-opus-5-5'], value: 'auto', default: 'auto', applies: 'At once, for the next review that starts.', ...over,
});

export const teamAnswer = (over: Partial<TeamAnswer> = {}): TeamAnswer => ({
  enabled: true, loaded: true, hardening: true, entries: [modeRow(), modelsRow(), setsRow(), rolesRow(), typesRow(), coordinatorRow(), checkRow(), checkModelRow()], models: MODELS,
  tools: TOOLS, roles: [role()], skipped_sets: {}, builtin_types: BUILTIN_TYPES as TeamAnswer['builtin_types'],
  tool_use: [
    { label: 'Tools of a connected service', use: 'a member' },
    { label: 'Use a website in a browser', use: 'a member' },
    { label: 'Send email', use: 'the coordinator' },
  ],
  checks: { clean: 0, found: 0, unavailable: 0, requests: 0, not_started: 0 }, ...over,
});
