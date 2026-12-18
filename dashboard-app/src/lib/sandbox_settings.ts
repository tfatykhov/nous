// F125: the sandbox: its tab of Limits and tools (the switch, the home network, the goals that may use it) and a goal's
// own part of it. Types, requests and words; the answers are those of nous/api/autonomy_routes.py,
// nous/autonomy/sandbox_files.py and nous/api/goal_routes.py. Every sentence the owner reads is here or comes from the
// server, shown as a text node only.

import { apiRequest } from './api';
import { fmtUtc } from './harness';
import { timed, type GoalDetail, type GoalMade } from './goals';
import type { EntryRow } from './autonomy_settings';

// ── Answers ─────────────────────────────────────────────────────────────────

/** A goal the owner allowed the sandbox, and what its programs say of it. */
export interface SandboxGoal {
  ref: string;
  title: string;
  state: string;
  home_open: boolean;
  repositories: number;
  running: boolean;
  last_snapshot: string | null;
  no_snapshot: string | null;
}
export type Tone = 'off' | 'ok' | 'warn' | 'error';
/** The sentence about the sandbox now. `since`: from when, where that is known. */
export interface SandboxStatus {
  tone: Tone;
  text: string;
  since: string | null;
}
export interface SandboxAnswer {
  enabled: boolean;
  loaded?: boolean;
  message?: string;
  entries?: EntryRow[];
  goals?: SandboxGoal[];
  status?: SandboxStatus;
}

export const MODE = 'box_mode';
export const HOME = 'box_home_mode';

// ── Requests ────────────────────────────────────────────────────────────────

export const readSandbox = (signal?: AbortSignal) =>
  timed((sig) => apiRequest<SandboxAnswer>('/autonomy/sandbox', 'GET', undefined, sig), signal);
/** What the programs report changes without the owner: read again this often. */
export const READ_EVERY_MS = 30_000;

/** What a goal has of the sandbox, as it is sent: all of it, so that nothing is half saved. */
export const NET_WORDS = { open: 'Open', allowlist: 'Only these sites', off: 'Off' };

// Check each preset against real gate traffic before relying on it. Package hosts and CDNs change.
export const SITE_PRESETS: Record<string, string[]> = {
  Python: ['pypi.org', 'files.pythonhosted.org'],
  Rust: ['crates.io', 'index.crates.io', 'static.crates.io'],
  Node: ['registry.npmjs.org'],
  Go: ['proxy.golang.org', 'sum.golang.org'],
  'Debian and Ubuntu': ['deb.debian.org', 'security.debian.org', 'archive.ubuntu.com', 'security.ubuntu.com'],
  'Docker Hub': ['registry-1.docker.io', 'auth.docker.io', 'production.cloudflare.docker.com', 'production.cloudfront.docker.com'],
  'Hugging Face': ['huggingface.co', '*.huggingface.co', '*.hf.co'],
  'GitHub reads': ['github.com', 'codeload.github.com', 'objects.githubusercontent.com', 'raw.githubusercontent.com', 'release-assets.githubusercontent.com'],
};

export interface GoalSandboxBody {
  net?: string;
  allow?: string[];
  on: boolean;
  home_open: boolean;
  repositories: string[];
  /** Of `repositories`: where its commands may open a pull request and merge it. */
  merge: string[];
  /** Whether its team may make repositories; null: as the owner's Team tab says. */
  make_repositories: boolean | null;
}
/** `was`: what the page showed when the change was made. The server refuses it when that is something else by now. */
export const saveGoalSandbox = (ref: string, body: GoalSandboxBody, was: GoalSandboxBody, confirm: boolean) =>
  timed((sig) => apiRequest<GoalDetail | GoalMade>(`/goals/${encodeURIComponent(ref)}/sandbox`, 'PUT', { ...body, was, confirm }, sig));

// ── Words ───────────────────────────────────────────────────────────────────

export const SANDBOX_SUBTITLE =
  'Separate containers in which teams run commands. A change takes effect within a minute, without a restart.';
export const SANDBOX_TITLE = 'Sandbox';
export const STATE_WORDS: Record<Tone, string> = { off: 'Off', ok: 'Ready', warn: 'Attention', error: 'Not working' };
export const STATE_PILLS: Record<Tone, string> = {
  off: '', ok: 'status-pill--ok', warn: 'status-pill--warn', error: 'status-pill--bad',
};
export const HOME_WORDS: Record<string, string> = { open: 'Open', closed: 'Closed' };
export const GOALS_TITLE = 'Goals you allowed it';
export const NO_GOALS_TEXT = 'None yet. You allow it on the page of a goal with a team, or when you make one.';
export const GOALS_LINK = 'Goals';
export const NO_REPOSITORY_TEXT = 'No repository yet.';
export const ADD_REPOSITORY_LABEL = 'Add a repository';
export const REPOSITORY_HINT = 'owner/name, spelled as its host spells it.';
export const SNAPSHOTS_TEXT =
  'While commands run, a snapshot of the goal\'s files is made every 30 minutes. The snapshots are on the same server, so they are not a backup. The files of a finished goal stay.';

/** The button that confirms a change. */
export const CONFIRM_LABELS: Record<string, string> = { [MODE]: 'Turn on' };

/** "Closed: … Since Nov 30 09:31 UTC." */
export const sinceText = (line: { text: string; since: string | null }) =>
  line.since ? `${line.text} Since ${fmtUtc(line.since)}.` : line.text;

export const modeText = (word: string) => (word === 'on' ? 'On.' : 'Off.');
export const homeText = (word: string) => (word === 'open' ? 'Open.' : 'Closed.');
const homeWords = (open: boolean) => (open ? 'Home network open.' : 'Home network closed.');
/** What the tab says of a goal under its name. */
export function sandboxGoalText(goal: SandboxGoal): string {
  const said = [homeWords(goal.home_open)];
  if (goal.repositories) said.push(goal.repositories === 1 ? '1 repository.' : `${goal.repositories} repositories.`);
  said.push(goal.last_snapshot ? `Last snapshot ${fmtUtc(goal.last_snapshot)}.` : 'No snapshot yet.');
  if (goal.running) said.push('A command is running.');
  return said.join(' ');
}
const GOAL_STATES: Record<string, string> = { draft: 'Draft', active: 'Active', paused: 'Paused' };
export const goalStateText = (state: string) => GOAL_STATES[state] ?? state;
export const noSnapshotText = (why: string) => `No new snapshot is made: ${why}.`;

// A goal's own part, on its page and on the form that makes it.
export const SANDBOX_OFF_TEXT = 'The sandbox is off. No command runs there until you turn it on.';
export const SANDBOX_TAB_LINK = 'Limits and tools, Sandbox';
export const SANDBOX_HOME_CHECK = 'Its commands reach the home network';
export const SANDBOX_REPOSITORIES_LABEL = 'Repositories (optional)';
export const SANDBOX_REPOSITORIES_HINT =
  "One in a line: owner/name, spelled as its host spells it. Commands may read each, push a new branch under nous-box/ and change this goal's own there. Others can be read as anyone can.";
export const SANDBOX_REPOSITORIES_TEXT =
  "The repositories its commands may read and push to with the server's key. A push can only make a new branch under nous-box/ or change this goal's own there. Others can be read as anyone can.";
export const SANDBOX_MERGE_TEXT =
  'Allow merging: its commands may open a pull request there and merge it into the main branch, with no one asking you. Allow it only where you can undo a change of the main branch.';
export const MERGE_ON_TEXT = 'May merge';
export const MERGE_LABELS = { allow: 'Allow merging', stop: 'Stop merging' };
export const SANDBOX_HOME_TEXT = 'Open: its commands reach the devices of your home network, while the home network is open on the Sandbox tab too.';
export const SANDBOX_ON_DONE = 'The team may use the sandbox.';
export const SANDBOX_OFF_DONE = 'The team may not use the sandbox any more.';
/** A finished goal's part, which can no longer be changed: what it had, and that its files stay. */
export function sandboxFinishedText(own: { allowed: boolean; home_open: boolean; repositories: string[]; merge: string[] }): string {
  if (!own.allowed) return 'This goal is finished. Its team was not allowed the sandbox when it ended.';
  let names = own.repositories.length ? `Repositories: ${own.repositories.join(', ')}.` : 'No repository.';
  if (own.merge.length) names += ` It could merge in ${own.merge.join(', ')}.`;
  return `This goal is finished. Its team was allowed the sandbox. ${homeWords(own.home_open)} ${names} Its files there stay.`;
}
export const sandboxSummary = (allowed: boolean) => (allowed ? 'Allowed' : 'Not allowed');
/** The button that confirms a change of a goal's part. */
export const GOAL_CONFIRM_LABEL = { on: 'Allow it', repository: 'Add it', merge: 'Allow merging' };
export const MAKE_LABEL = 'Its team may make repositories';
export const MAKE_WORDS: [string, string][] = [['default', 'As the Team tab'], ['yes', 'Yes'], ['no', 'No']];
export const MAKE_DONE: Record<string, string> = {
  yes: 'Its team may make repositories.', no: 'Its team may not make repositories.', default: 'Its team makes repositories as the Team tab says.',
};
export const MADE_TEXT = 'Made by the team';
/** What letting its team make repositories means, under which account, and what the Team tab says now. */
export const makeText = (account: string | null, teamTab: boolean) =>
  `Up to 3 private repositories under ${account ?? "the relay's account once it reports it"}, with names it chooses. None is ever `
  + `deleted or renamed. The Team tab says ${teamTab ? 'yes' : 'no'}.`;

/** The repositories typed one in a line, without empty lines and repeats. */
export const typedRepositories = (text: string): string[] => [
  ...new Set(text.split(/[\n,]/).map(typedRepository).filter((name) => name !== '')),
];

/** A repository as it is sent: the address of its page and `.git` are taken off, the spelling stays. */
export function typedRepository(text: string): string {
  const name = text.trim().replace(/^https?:\/\/[^/]+\//i, '');
  return name.replace(/\/+$/, '').replace(/\.git$/, '');
}
