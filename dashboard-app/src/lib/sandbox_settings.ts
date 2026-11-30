// F125: the Sandbox tab of Limits and tools: the switch, the goal, the home network and the repositories of the separate
// box. Types, requests and words; the answers are those of nous/api/autonomy_routes.py and nous/autonomy/sandbox_files.py.
// Every sentence the owner reads is here or comes from the server, shown as a text node only.

import { apiRequest } from './api';
import { fmtUtc } from './harness';
import { timed } from './goals';
import type { EntryRow } from './autonomy_settings';

// ── Answers ─────────────────────────────────────────────────────────────────

/** A goal the sandbox can be given to. */
export interface GoalChoice {
  ref: string;
  title: string;
  state: string;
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
  goals?: GoalChoice[];
  status?: SandboxStatus;
}

export const MODE = 'box_mode';
export const GOAL = 'box_goal';
export const HOME = 'box_home_mode';
export const REPOSITORIES = 'box_repositories';

// ── Requests ────────────────────────────────────────────────────────────────

export const readSandbox = (signal?: AbortSignal) =>
  timed((sig) => apiRequest<SandboxAnswer>('/autonomy/sandbox', 'GET', undefined, sig), signal);
/** What the programs report changes without the owner: read again this often. */
export const READ_EVERY_MS = 30_000;

// ── Words ───────────────────────────────────────────────────────────────────

export const SANDBOX_SUBTITLE =
  'A separate container in which the team of one goal runs commands. A change takes effect within a minute, without a restart.';
export const SANDBOX_TITLE = 'Sandbox';
export const STATE_WORDS: Record<Tone, string> = { off: 'Off', ok: 'Ready', warn: 'Attention', error: 'Not working' };
export const STATE_PILLS: Record<Tone, string> = {
  off: '', ok: 'status-pill--ok', warn: 'status-pill--warn', error: 'status-pill--bad',
};
export const HOME_WORDS: Record<string, string> = { open: 'Open', closed: 'Closed' };
export const NO_GOAL_TEXT = 'No goal';
export const NO_GOALS_TEXT = 'No goal can have the sandbox yet. It needs a goal with a team, a draft or an active one.';
export const GOALS_LINK = 'Goals';
export const NO_REPOSITORY_TEXT = 'No repository yet.';
export const ADD_REPOSITORY_LABEL = 'Add a repository';
export const REPOSITORY_HINT = 'owner/name, spelled as its host spells it.';
export const SNAPSHOTS_TEXT =
  'While commands run, a snapshot of the folder is made every 30 minutes. The snapshots are on the same server, so they are not a backup.';

/** The button that confirms a change. */
export const CONFIRM_LABELS: Record<string, string> = { [MODE]: 'Turn on', [REPOSITORIES]: 'Add it' };

/** "Closed: … Since Nov 30 09:31 UTC." */
export const sinceText = (line: { text: string; since: string | null }) =>
  line.since ? `${line.text} Since ${fmtUtc(line.since)}.` : line.text;

export const modeText = (word: string) => (word === 'on' ? 'On.' : 'Off.');
export const homeText = (word: string) => (word === 'open' ? 'Open.' : 'Closed.');
export const goalText = (ref: string) => (ref ? `${ref} is picked.` : 'No goal is picked.');

/** A goal in the list: "G-0012 Read the notes (draft)". */
export const goalLabel = (goal: GoalChoice) => `${goal.ref} ${goal.title}${goal.state === 'draft' ? ' (draft)' : ''}`;

/** The goals the list offers, the picked one among them also when it cannot be picked any more. */
export function goalChoices(value: string, goals: GoalChoice[]): { ref: string; label: string }[] {
  const rows = goals.map((goal) => ({ ref: goal.ref, label: goalLabel(goal) }));
  if (value && !goals.some((goal) => goal.ref === value)) rows.unshift({ ref: value, label: value });
  return [{ ref: '', label: NO_GOAL_TEXT }, ...rows];
}

/** A repository as it is sent: the address of its page and `.git` are taken off, the spelling stays. */
export function typedRepository(text: string): string {
  const name = text.trim().replace(/^https?:\/\/[^/]+\//i, '');
  return name.replace(/\/+$/, '').replace(/\.git$/, '');
}
