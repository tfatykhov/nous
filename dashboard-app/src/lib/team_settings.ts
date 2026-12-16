// F123: the Team tab of Limits and tools: a role, a model and a tool list for each task. Types, requests and words; the
// answers are those of nous/api/autonomy_routes.py and nous/autonomy/team.py. Every sentence the owner reads is here or
// comes from the server, shown as a text node only.

import { apiRequest } from './api';
import { fmtUtc } from './harness';
import { timed } from './goals';
import { ACTOR_WORDS, SWITCH_WORDS, listWords, type Change, type EntryChanged, type EntryRow } from './autonomy_settings';

// ── Answers ─────────────────────────────────────────────────────────────────

/** A model the owner can pick. `configured`: one of the server's two. */
export interface ModelRow {
  id: string;
  note: string;
  configured: boolean;
}
/** A tool a set can name, with what one list may not mix. */
export interface ToolChoice {
  name: string;
  label: string;
  reads_private: boolean;
  sends_out: boolean;
  /** A member of a team may have it: only these can be a member type's. */
  member: boolean;
  /** One of the sandbox's: a member with it needs a goal that has the sandbox. */
  sandbox: boolean;
}
/** A skill that can be a role. `approved_version` null: not a role. `problem`: why an approved one cannot be used now. */
export interface RoleRow {
  id: string;
  name: string;
  description: string;
  version: number;
  approved_version: number | null;
  problem: string | null;
}
/** The text of a skill now, and of the version the owner approved. */
export interface RoleText {
  enabled: boolean;
  id: string;
  name: string;
  version: number;
  text: string | null;
  approved_version: number | null;
  approved_text: string | null;
}
/** A setting of the team: an entry whose value may be an object. */
export type TeamRow = Omit<EntryRow, 'value' | 'default'> & { value: TeamValue; default: TeamValue };
/** The check of team briefs since the start of the UTC day. `requests`: what counts against the day's limit. */
export interface CheckCounts {
  clean: number;
  found: number;
  unavailable: number;
  requests: number;
  not_started: number;
}
export interface ToolUse { label: string; use: string }
export interface TeamAnswer {
  enabled: boolean;
  loaded?: boolean;
  message?: string;
  hardening?: boolean;
  entries?: TeamRow[];
  models?: ModelRow[];
  tools?: ToolChoice[];
  /** Who in a team uses each tool a goal may be allowed. */
  tool_use?: ToolUse[];
  roles?: RoleRow[];
  /** The saved sets that may not stand now, by name with why not: a task that names one is refused. */
  skipped_sets?: Record<string, string>;
  /** The same for member types: a task given one of these is refused. */
  skipped_types?: Record<string, string>;
  /** The member types that come with Nous. The saved value holds only the owner's changes over them. */
  builtin_types?: Record<string, MemberType>;
  checks?: CheckCounts;
}
export interface Undone { enabled: true; changed: boolean }

export type ToolSets = Record<string, string[]>;
export type Roles = Record<string, number>;
/** A named kind of member: one sentence on what it does, its tools, and optionally a role (by name) and a model. */
export interface MemberType { about: string; tools: string[]; role?: string; model?: string }
/** The owner's types and changes: a type under a built-in name replaces it, null hides it, no key keeps it as built. */
export type MemberTypes = Record<string, MemberType | null>;
/** What a team entry is saved as. */
export type TeamValue = boolean | string | string[] | ToolSets | Roles | MemberTypes;

export const MODE = 'worker_options_mode';
export const MODELS = 'worker_models';
export const SETS = 'worker_tool_sets';
export const ROLES = 'worker_personas';
export const TYPES = 'worker_member_types';
export const COORDINATOR = 'coordinator_mode';
export const RESOURCES = 'goal_resource_mode';
export const FORMATION = 'team_formation_mode';
export const CHECK = 'brief_check_mode';
export const CHECK_MODEL = 'brief_check_model';
/** The model that reads a workspace file when read_file is asked a question about it. */
export const FILE_MODEL = 'file_analysis_model';
export const AUTO_FINISH = 'goal_auto_finish_mode';
/** Online members share a folder of their session. */
export const SHARED_OUT = 'team_online_shared_mode';
/** The connected tools a waiting plan step does not hold, as they only read. */
export const READ_ONLY = 'team_read_only_tools';
export const READ_ONLY_ADD_LABEL = 'Add a tool';
export const READ_ONLY_HINT = 'The full name, such as mcp__docs__search.';
export const READ_ONLY_NONE_TEXT = 'None. A waiting plan step holds every call of a connected service.';
/** The owner's lists of team permissions: skills members may not read, public facts the brief check passes,
 *  workspace folders whose files online members may get, and the owner's folders they may never read. */
export const PRIVATE_SKILLS = 'team_private_skills';
export const PUBLIC_FACTS = 'team_public_facts';
export const SHAREABLE_FOLDERS = 'team_shareable_folders';
export const CLOSED_FOLDERS = 'team_closed_folders';
/** The lists edited one name at a time, in the screen's order: the id stem of the card, the label of the field, the
 *  hint under it, and what an empty list means. */
export const NAME_LISTS: { key: string; id: string; add: string; hint: string; none: string }[] = [
  { key: READ_ONLY, id: 'read-only', add: READ_ONLY_ADD_LABEL, hint: READ_ONLY_HINT, none: READ_ONLY_NONE_TEXT },
  {
    key: PRIVATE_SKILLS, id: 'private-skills', add: 'Add a skill', hint: 'Its name as Roles lists it. Case does not matter.',
    none: 'None. Members may read any skill Nous offers them.',
  },
  {
    key: PUBLIC_FACTS, id: 'public-facts', add: 'Add a fact', hint: 'One fact each, such as your name, an email address or the link of a profile.',
    none: 'None. The check judges every name, address and handle in a brief.',
  },
  {
    key: SHAREABLE_FOLDERS, id: 'shareable-folders', add: 'Add a folder', hint: 'A folder of the workspace, such as sites or reports/daily: up to four parts, none hidden. * opens every folder except the closed ones.',
    none: "None. No folder of the workspace is open to members that can go online.",
  },
  {
    key: CLOSED_FOLDERS, id: 'closed-folders', add: 'Add a folder',
    hint: 'A folder of the workspace, such as email-drafts or notes/private: up to four parts, none hidden. Always closed: intentions, goals, attachments, claude-jobs, .nous-undo, secrets, health, health-data, identity, skills.',
    none: 'Only the built-in folders are closed.',
  },
];
/** Whether the team of a goal that says nothing of its own may make private repositories. */
export const MAKE_REPOSITORIES = 'team_repositories_mode';
/** The team review gate (nous/goals/review_contract.py): the emergency switch, a boolean, and the reviewer's model. */
export const REVIEW = 'goal_review_enabled';
export const REVIEW_MODEL = 'goal_review_model';
/** Where the activation request's answers stand on the card. */
export const ACTIVATE = 'review-activate';

// ── Requests ────────────────────────────────────────────────────────────────

export const readTeam = (signal?: AbortSignal) =>
  timed((sig) => apiRequest<TeamAnswer>('/autonomy/team', 'GET', undefined, sig), signal);
export const readRole = (id: string, signal?: AbortSignal) =>
  timed((sig) => apiRequest<RoleText>(`/autonomy/team/roles/${encodeURIComponent(id)}`, 'GET', undefined, sig), signal);
/** A team entry's new value. `confirm` only after the owner read what it does. `expected`: the setting's newest change
 *  as the page shows it (null: none yet); the server refuses the save when there is a newer one. */
export const saveTeam = (key: string, value: TeamValue, confirm: boolean, expected: number | null) =>
  timed((signal) => apiRequest<EntryChanged>(`/autonomy/entries/${encodeURIComponent(key)}`, 'PUT', { value, confirm, expected }, signal));
/** Back to the default. */
export const resetTeam = (key: string) =>
  timed((signal) => apiRequest<EntryChanged>(`/autonomy/entries/${encodeURIComponent(key)}`, 'DELETE', undefined, signal));
/** Restore what a change replaced. */
export const undoChange = (id: number, confirm: boolean) =>
  timed((signal) => apiRequest<Undone>(`/autonomy/log/${encodeURIComponent(String(id))}/undo`, 'POST', { confirm }, signal));
/** The owner's request to activate review: kept once, it takes effect at the next restart. */
export interface ActivationAnswer { requested_at: string; pending_restart: boolean }
export const activateReview = () =>
  timed((signal) => apiRequest<ActivationAnswer>('/goals/reviews/activate', 'POST', {}, signal));
/** GET /goals/reviews/status: the agent's review at this boot; `{enabled: false}` with goals off. */
export interface ReviewStatus {
  enabled: boolean;
  mode?: 'dormant' | 'blocked' | 'ready';
  requested_at?: string | null;
  pending_restart?: boolean;
  activated_at?: string | null;
  /** Why the gate is blocked, in the server's words (untrusted text, bounded by the server); null unless blocked. */
  problem?: string | null;
}
export const readReviewStatus = (signal?: AbortSignal) =>
  timed((sig) => apiRequest<ReviewStatus>('/goals/reviews/status', 'GET', undefined, sig), signal);

// ── Words ───────────────────────────────────────────────────────────────────

export const TEAM_SUBTITLE =
  'What a task may be given when Nous starts it: a role, a model, and the only tools it gets. A change applies to tasks made after it.';
export const TEAM_TITLE = 'Tasks';
export const MODELS_TITLE = 'Models for tasks';
export const SETS_TITLE = 'Tool sets';
export const ROLES_TITLE = 'Roles';
export const TYPES_TITLE = 'Member types';
export const NEW_TYPE_LABEL = 'New type';
export const TYPE_NAME_HINT = 'Lowercase letters, digits and -, at most 24.';
export const ABOUT_LABEL = 'What it does, in one sentence';
export const FROM_SET_LABEL = 'Start from a tool set';
export const NO_ROLE_TEXT = 'No role';
export const ANY_MODEL_TEXT = "The task's usual model";
export const BUILT_IN_TEXT = 'Built in';
export const EDITED_TEXT = 'Built in, changed';
export const HIDDEN_TEXT = 'Built in, hidden. A coordinator cannot give a task this type.';
export const BACK_LABEL = 'Back to built-in';
export const SHOW_LABEL = 'Show again';
export const SANDBOX_NEEDED_TEXT = 'Needs a goal with the sandbox.';
export const COORDINATOR_TITLE = 'Goals with a team';
/** The three answers to what happens before a member that can go online gets its task. */
export const CHECK_WORDS: Record<string, string> = {
  refuse: 'Do not start it', check: 'Check its brief', skip: 'Start it without a check',
};
export const CHECK_TRY_TEXT = 'Try the check on 40 made-up briefs before you use it.';
export const CHECK_KEPT_TEXT =
  "What a check finds is quoted to the coordinator, and to you when it stopped a task twice, and kept for 14 days. A message on your phone and a card that was sent to you keep it. A brief stays with its task, as every task's text does, and Nous can look it up. Your censors' text can be part of the instructions of a member that does not go online.";
export const TOOL_USE_TITLE = 'Who uses the tools you allow a goal';
export const ROLES_NEEDED_TEXT = 'A team also needs "Give each task a role, a model and its own tools" to be on.';
export const HARDENING_OFF_TEXT =
  'This server does not check the reports of tasks (NOUS_SUBTASK_HARDENING_ENABLED is off), so a role and a tool list cannot be given until it does.';
export const DEFAULT_MODELS_TEXT = "The server's two models. Adding or removing one starts your own list.";
export const SERVER_MODEL_TEXT = 'Set on the server';
export const ADD_MODEL_LABEL = 'Add a model';
export const PICK_TEXT = 'Pick one';
export const DEFAULT_MODELS_LABEL = "Use the server's two";
export const DEFAULT_SETS_LABEL = 'Use the starting sets';
export const NEW_SET_LABEL = 'New set';
export const SET_NAME_LABEL = 'Name of the set';
export const SET_NAME_HINT = 'Lowercase letters, digits, - and _. A task names it as set:name.';
export const NO_ROLES_TEXT = 'No skill can be a role yet. A skill becomes one to choose here once Nous has learned it.';
export const SEARCH_AT = 8;
export const SAVED_TEXT = 'Saved.';
export const UNDO_LABEL = 'Undo';
export const UNDONE_TEXT = 'Undone.';
export const NO_TEXT = 'This version has no text.';

/** The three groups a set's tools are picked from: the first two do not go together. */
export const TOOL_SIDES = [
  { key: 'private', words: 'Reads private things', has: (t: ToolChoice) => t.reads_private },
  { key: 'out', words: 'Sends things out', has: (t: ToolChoice) => t.sends_out },
  { key: 'neither', words: 'Neither', has: (t: ToolChoice) => !t.reads_private && !t.sends_out },
] as const;

// The review card's words.
export const MODEL_AUTO = 'auto';
export const MODEL_AUTO_WORDS = 'Automatic';
export const reviewModelWords = (id: string) => (id === MODEL_AUTO ? MODEL_AUTO_WORDS : id);
export const reviewOnWords = (on: boolean) => (on ? 'On' : 'Off');
export const ACTIVATE_TITLE = 'Review on this server';
export const ACTIVATE_LABEL = 'Activate review';
export const ACTIVATE_CONFIRM_LABEL = 'Request it';
export const ACTIVATE_KEPT_TEXT = 'Your request is kept.';
export const ACTIVATE_TEXT =
  'Review is not used until you ask for it here and Nous restarts. Until that restart, teams work as they do now. The two settings above can be changed at any time, before or after.';
/** The policy that will hold once review is active, said in words at the request: also when the switch is off. */
export function activateSentence(on: unknown, model: unknown): string {
  const id = String(model ?? MODEL_AUTO);
  const policy = on === false
    ? 'Review is off now: once it is active, nothing is held for review until you turn it on.'
    : `Review is on now: once it is active, a team's file or report is reviewed by ${id === MODEL_AUTO ? 'a model picked for each review' : id} before it is sent.`;
  return `${policy} The request takes effect after the next restart of Nous, not now.`;
}
export const activatedText = (at: string) =>
  `Requested ${fmtUtc(at)}. Review starts after the next restart of Nous; until then teams work as they do now.`;
/** The server's reason the gate is blocked, said as text after this label. */
export const BLOCKED_WHY_LABEL = 'Why it is blocked:';
/** The owner may ask for activation: review is not active and has not been asked for. */
export const mayActivate = (status: ReviewStatus | null) =>
  status?.enabled === true && status.mode === 'dormant' && !status.requested_at;
/** Where review stands on this server, in words; null: the status could not be read. */
export function reviewStatusText(status: ReviewStatus | null): string {
  if (status === null) return 'Could not read whether review is active. Refresh to try again.';
  if (!status.enabled) return 'Goals are off, so no team work is reviewed.';
  if (status.mode === 'ready') return status.activated_at ? `Review is active since ${fmtUtc(status.activated_at)}.` : 'Review is active.';
  if (status.mode === 'dormant') {
    return status.requested_at ? activatedText(status.requested_at) : 'Review is not active yet. Teams work as they do now.';
  }
  return 'Review is blocked: it could not be confirmed when Nous started, so team work is held and nothing a team makes is sent. The next restart of Nous checks again.';
}

export const modeText = (word: string) =>
  word === 'on' ? 'On. New tasks may be given a role, a model and a tool list.' : 'Off. Tasks run as before.';

/** A tool's label, or its name for one the server did not list. */
export const toolWords = (name: string, tools: ToolChoice[]) => tools.find((t) => t.name === name)?.label ?? name;

/** Why these tools cannot be one set (or type), in plain words; null when they can. */
export function clashText(names: string[], tools: ToolChoice[], what = 'set'): string | null {
  const chosen = tools.filter((t) => names.includes(t.name));
  const reads = chosen.filter((t) => t.reads_private).map((t) => t.label);
  const sends = chosen.filter((t) => t.sends_out).map((t) => t.label);
  if (!reads.length || !sends.length) return null;
  return `This ${what} would both read private things (${listWords(reads)}) and send things out (${listWords(sends)}). Keep one side.`;
}

/** Whether a name can be a new set's. */
export function setNameProblem(name: string, sets: ToolSets): string | null {
  if (!/^[a-z][a-z0-9_-]{0,30}$/.test(name)) return 'Use lowercase letters, digits, - or _, starting with a letter.';
  return Object.hasOwn(sets, name) ? 'There is already a set of that name.' : null;
}
/** Whether a name can be a new member type's: no _, as "<type> 1" names a member. */
export function typeNameProblem(name: string, types: MemberTypes): string | null {
  if (!/^[a-z][a-z0-9-]{0,23}$/.test(name)) return 'Use lowercase letters, digits or -, starting with a letter, at most 24.';
  return Object.hasOwn(types, name) ? 'There is already a type of that name.' : null;
}
/** Whether a type's tools need a goal that has the sandbox. */
export const needsSandbox = (names: string[], tools: ToolChoice[]) => tools.some((t) => t.sandbox && names.includes(t.name));

/** The models in use: the owner's list, or the server's two. */
export function modelsInUse(row: TeamRow | undefined, models: ModelRow[]): string[] {
  const saved = Array.isArray(row?.value) ? row.value : [];
  return saved.length ? saved : models.filter((m) => m.configured).map((m) => m.id);
}

export type RoleState = 'role' | 'changed' | 'broken' | 'none';
export function roleState(role: RoleRow): RoleState {
  if (role.approved_version === null) return 'none';
  if (role.problem !== null) return 'broken';
  return versionState(role);
}
/** The state of the version that is there now: of a row of the list, or of a text as it was read. */
export function versionState(of: { version: number; approved_version: number | null }): 'role' | 'changed' | 'none' {
  if (of.approved_version === null) return 'none';
  return of.approved_version === of.version ? 'role' : 'changed';
}
export function roleText(role: RoleRow): string {
  switch (roleState(role)) {
    case 'none': return 'Not a role';
    case 'broken': return `Cannot be used: this skill ${role.problem}.`;
    case 'changed': return `A role at version ${role.approved_version}. Version ${role.version} is not approved.`;
    default: return `A role at version ${role.approved_version}`;
  }
}

/** The roles first, then the other skills, each by name. */
export const rolesSorted = (roles: RoleRow[]) =>
  [...roles].sort((a, b) => Number(a.approved_version === null) - Number(b.approved_version === null) || a.name.localeCompare(b.name));

// ── A draft and the page it was begun on ────────────────────────────────────
// One rule for a set in edit, a model that was picked and a role's text that is open: the draft keeps the newest change
// of its setting as it was when it was begun, and a save sends that one, never a newer one the page has read since. When
// the page has read a newer one, the words below stand by the draft until the owner takes the newer one up.

export const KEEP_LABEL = 'Keep my change';
export const READ_AGAIN_LABEL = 'Read it again';
export const ROLES_MOVED_TEXT = 'The roles were changed after you opened this text.';

/** What happened to a set (null: a new one) since its edit was begun, when it held `base`. */
export function setMovedText(name: string | null, base: string[], sets: ToolSets, tools: ToolChoice[]): string {
  if (name === null) return 'The tool sets were changed after you began this one. They are shown as they are now, and your draft is still here.';
  if (!Object.hasOwn(sets, name)) return `The set ${name} was removed after you began to edit it. Your draft is still here: saving it makes the set again.`;
  const same = JSON.stringify([...sets[name]].sort()) === JSON.stringify([...base].sort());
  if (same) return 'Another tool set was changed after you began to edit this one. Your draft is still here.';
  return `The set ${name} was changed after you began to edit it. It now holds ${listWords(sets[name].map((tool) => toolWords(tool, tools)))}. Your draft is still here: saving it replaces that.`;
}
export const modelsMovedText = (inUse: string[]) => `The list was changed after you picked a model. It is now ${listWords(inUse)}.`;

export type DiffLine = { kind: 'same' | 'added' | 'removed'; text: string };

/** The lines of two texts side by side: the longest run of common lines kept, the rest removed or added. */
export function diffLines(before: string, after: string): DiffLine[] {
  const a = before.split('\n');
  const b = after.split('\n');
  const len: number[][] = Array.from({ length: a.length + 1 }, () => new Array<number>(b.length + 1).fill(0));
  for (let i = a.length - 1; i >= 0; i--) {
    for (let j = b.length - 1; j >= 0; j--) {
      len[i][j] = a[i] === b[j] ? len[i + 1][j + 1] + 1 : Math.max(len[i + 1][j], len[i][j + 1]);
    }
  }
  const out: DiffLine[] = [];
  let i = 0;
  let j = 0;
  while (i < a.length || j < b.length) {
    if (i < a.length && j < b.length && a[i] === b[j]) { out.push({ kind: 'same', text: a[i] }); i++; j++; }
    else if (j >= b.length || (i < a.length && len[i + 1][j] >= len[i][j + 1])) { out.push({ kind: 'removed', text: a[i] }); i++; }
    else { out.push({ kind: 'added', text: b[j] }); j++; }
  }
  return out;
}

const DEFAULT_WORDS: Record<string, string> = {
  [MODE]: 'Off', [MODELS]: "the server's two", [SETS]: 'the starting sets', [ROLES]: 'none', [TYPES]: 'the built-in types',
  [COORDINATOR]: 'Off', [FORMATION]: 'Off', [RESOURCES]: 'Off', [CHECK]: CHECK_WORDS.refuse, [CHECK_MODEL]: 'claude-haiku-5-5', [FILE_MODEL]: 'claude-haiku-5-5',
  [AUTO_FINISH]: 'On', [SHARED_OUT]: 'Off', [READ_ONLY]: 'none', [MAKE_REPOSITORIES]: 'On',
  [PRIVATE_SKILLS]: 'none', [PUBLIC_FACTS]: 'none', [SHAREABLE_FOLDERS]: 'none', [CLOSED_FOLDERS]: 'none',
  [REVIEW]: 'On', [REVIEW_MODEL]: MODEL_AUTO_WORDS,
};
const count = (n: number, one: string, many: string) => `${n} ${n === 1 ? one : many}`;

/** What the check did today, in one line; null before its first one. */
export function checksText(checks: CheckCounts | undefined): string | null {
  if (!checks) return null;
  const made = checks.clean + checks.found + checks.unavailable;
  if (!made && !checks.not_started) return 'No check today (UTC).';
  return `Today (UTC): ${count(made, 'check', 'checks')}, ${checks.clean} clean, ${checks.found} with something found, ${checks.unavailable} without an answer. ${count(checks.not_started, 'task', 'tasks')} not started.`;
}
export const coordinatorText = (word: string) =>
  word === 'on' ? 'On. A new goal may be made with a team.' : 'Off. No new team starts. A team that is working finishes.';

function valueWords(key: string, value: unknown): string {
  if (value === null || value === undefined) return DEFAULT_WORDS[key] ?? 'the default';
  if (key === MODE || key === COORDINATOR || key === FORMATION || key === RESOURCES || key === AUTO_FINISH || key === SHARED_OUT || key === MAKE_REPOSITORIES) return SWITCH_WORDS[String(value)] ?? String(value);
  if (NAME_LISTS.some((list) => list.key === key)) return Array.isArray(value) && value.length ? listWords(value.map(String)) : DEFAULT_WORDS[key];
  if (key === CHECK) return CHECK_WORDS[String(value)] ?? String(value);
  if (key === REVIEW) return typeof value === 'boolean' ? reviewOnWords(value) : String(value);
  if (key === REVIEW_MODEL) return reviewModelWords(String(value));
  if (key === MODELS) return Array.isArray(value) && value.length ? listWords(value.map(String)) : DEFAULT_WORDS[MODELS];
  const size = typeof value === 'object' ? Object.keys(value as object).length : 0;
  if (key === SETS) return count(size, 'set', 'sets');
  if (key === ROLES) return size ? count(size, 'role', 'roles') : 'none';
  if (key === TYPES) return size ? count(size, 'change', 'changes') : DEFAULT_WORDS[TYPES];
  return String(value);
}

/** What a change of the sets or the roles did, by name; null for any other change. */
function objectChange(change: Change, roles: RoleRow[], builtins: object): string | null {
  if (change.key !== SETS && change.key !== ROLES && change.key !== TYPES) return null;
  const was = (change.old ?? {}) as Record<string, unknown>;
  const is = (change.new ?? {}) as Record<string, unknown>;
  if (change.old === null && change.key !== ROLES) return null;
  if (change.new === null) return null;
  const named = (key: string) => (change.key !== ROLES ? key : (roles.find((r) => r.id === key)?.name ?? 'a skill'));
  // A member type saved as null hides a built-in; one whose key goes is a built-in again (or, if it had none, removed).
  const gone = (key: string) => (was[key] === null ? 'shown again' : change.key === TYPES && Object.hasOwn(builtins, key) ? 'back to built-in' : 'removed');
  const parts = [
    ...Object.keys(is).filter((key) => !Object.hasOwn(was, key)).map((key) => `${named(key)} ${is[key] === null ? 'hidden' : 'added'}`),
    ...Object.keys(was).filter((key) => !Object.hasOwn(is, key)).map((key) => `${named(key)} ${gone(key)}`),
    ...Object.keys(is).filter((key) => Object.hasOwn(was, key) && JSON.stringify(was[key]) !== JSON.stringify(is[key])).map((key) => `${named(key)} ${is[key] === null ? 'hidden' : 'changed'}`),
  ];
  return parts.length ? listWords(parts) : null;
}

/** A change of the team's settings as the list says it. */
export function teamChangeLine(change: Change, roles: RoleRow[], builtins: object = {}): string {
  const who = `${ACTOR_WORDS[change.actor] ?? change.actor}, ${fmtUtc(change.at)}`;
  const what = objectChange(change, roles, builtins) ?? `${valueWords(change.key, change.old)} to ${valueWords(change.key, change.new)}`;
  return `${change.label ?? change.key}: ${what}, ${who}`;
}
