// Settings to UI, Phase 1a: the Settings screen's types, requests and words over GET, PUT and DELETE
// /autonomy/settings (nous/api/autonomy_routes.py `setting_row`, `settings_list`, `change_setting`). Every route needs
// the owner's or the proxy's secret (the login proxy adds it). A label or help text the server sends is shown as a text
// node only. The read and failure helpers are the Limits screen's (lib/autonomy_settings.ts).

import { apiRequest, type ApiAnswerError } from './api';
import { timed } from './goals';
import { n, type Change } from './autonomy_settings';

/** `default`: nobody set it; `server`: the server's environment set it; `here`: saved on this screen. */
export type SettingSource = 'default' | 'server' | 'here';
export type SettingType = 'bool' | 'int' | 'float' | 'str' | 'choice';
export type SettingValue = boolean | number | string | null;

export interface SettingRow {
  models_page?: boolean;
  key: string;
  /** Its environment variable. */
  env: string;
  label: string;
  help: string;
  type: SettingType;
  choices: SettingValue[] | null;
  /** The range: null for a setting without one (a switch). */
  low: number | null;
  high: number | null;
  /** May be empty (a score). */
  unit: string;
  /** What the readers use now; for a setting that applies after a restart, what the next start will use. */
  value: SettingValue;
  /** From the environment, or the default. */
  server_value: SettingValue;
  default: SettingValue;
  source: SettingSource;
  /** A machine word (`at_once`, `restart`), never shown as it is. */
  applies: string;
  /** A `restart` setting's value in use until the next start (null or absent for any other). */
  running?: SettingValue;
  /** Its newest change; its id is what a save or a reset sends as `expected`. */
  last_change: Change | null;
  /** The value stored for it, null when none. Stored but not `here`: the readers do not use it. */
  saved?: SettingValue;
  /** Where it sits on the screen (an older server sends neither: the row lands in the card "Settings"). */
  card?: string;
  group?: string;
  /** The switches it does nothing without. `own`: the switch has a row here, so the owner can turn it on. */
  depends_on?: SettingParent[];
  /** Folded under "advanced" in a long group. */
  advanced?: boolean;
}
export interface SettingParent { key: string; env?: string; label: string; on: boolean; own: boolean }

/** `kill_switch`: the server ignores every saved value (NOUS_SETTINGS_OVERRIDES_IGNORED). */
export interface Peer {
  id: string;
  name: string;
  mode: 'auto' | 'ask' | 'off';
  invited: boolean;
  date: string;
  version: number;
  state: 'connected' | 'paused' | 'disconnected';
  notice: string;
  page?: number;
  older?: boolean;
  items?: { id: string; time: string; text: string; outgoing: boolean; topic: string;
    reason: string; kind: string; status: string; tokens: number }[];
}

export interface SharingState {
  people: Peer[];
  paused: boolean;
  pending: { id: string; name: string; address: string; stage: string } | null;
  code?: string;
}

export interface SharingAction {
  action: string;
  name?: string;
  address?: string;
  setup?: string;
  mode?: string;
  connection?: string;
  code?: string;
  page?: number;
}

export const changeSharing = (change: SharingAction) =>
  timed((signal) => apiRequest<SharingState>('/autonomy/sharing', 'POST', change, signal));

export interface SettingsAnswer {
  sharing?: SharingState;
  enabled: boolean;
  loaded?: boolean;
  message?: string;
  kill_switch?: boolean;
  settings?: SettingRow[];
}
export interface SettingChanged { enabled: true; changed: boolean; setting: SettingRow }

const BASE = '/autonomy/settings';
/** A setting's route. A key is encoded as a path segment whatever it holds. */
export const settingPath = (key: string) => `${BASE}/${encodeURIComponent(key)}`;
/** The id of the change the page read, which the server compares with its newest (409 when they differ). */
const expectedOf = (row: SettingRow) => row.last_change?.id ?? null;

export const readSettings = (signal?: AbortSignal) =>
  timed((sig) => apiRequest<SettingsAnswer>(BASE, 'GET', undefined, sig), signal);
export const saveSetting = (row: SettingRow, value: SettingValue) =>
  timed((signal) => apiRequest<SettingChanged>(settingPath(row.key), 'PUT', { value, expected: expectedOf(row) }, signal));
/** Back to the server's value. */
export const resetSetting = (row: SettingRow) =>
  timed((signal) => apiRequest<SettingChanged>(settingPath(row.key), 'DELETE', { expected: expectedOf(row) }, signal));

/** What a number input holds, as the request sends it: a plain decimal as a number, anything else as typed, so the
 * server says why not. */
export function typedNumber(text: string): number | string {
  const t = text.trim();
  return /^-?(\d{1,12}(\.\d{0,12})?|\.\d{1,12})$/.test(t) ? Number(t) : t;
}

/** A value as the screen writes it: On or Off for a switch, a number as sent (0.05 stays 0.05). */
export function valueText(value: SettingValue): string {
  if (value === true) return 'On';
  if (value === false) return 'Off';
  if (value === null) return 'none';
  return typeof value === 'number' && Number.isInteger(value) ? n(value) : String(value);
}

const withUnit = (text: string, unit: string) => (unit ? `${text} ${unit}` : text);

/** A row's value in words: a choice by its words ("Automatic"), anything else as `valueText` writes it. */
const shownValue = (row: SettingRow, value: SettingValue) =>
  row.type === 'choice' && typeof value === 'string' ? choiceText(value) : valueText(value);

/** Whether `word` is the choice the row holds now; the server's words compare in lower case. */
export const isChosen = (row: SettingRow, word: SettingValue) =>
  String(row.value).toLowerCase() === String(word).toLowerCase();

/** "From 1 to 200 results", "From 0 to 1"; empty for a setting without a range. */
export const settingRangeText = (row: SettingRow) =>
  row.low === null || row.high === null ? '' : withUnit(`From ${valueText(row.low)} to ${valueText(row.high)}`, row.unit);

/** Where the value comes from, in words; a value set here names the server's value beside it. */
export function sourceText(row: SettingRow): string {
  if (row.source === 'here') return `Set here. The server's value is ${withUnit(shownValue(row, row.server_value), row.unit)}.`;
  if (row.source === 'server') return `Set on the server, by ${row.env}.`;
  return 'Default.';
}

/** A stored value the readers do not use, and why; empty when there is none. */
export function unusedText(row: SettingRow, killSwitch: boolean): string {
  const saved = row.saved ?? null;
  if (saved === null || row.source === 'here') return '';
  const why = killSwitch ? 'saved values are ignored on this server' : 'it was not accepted at start, see the server log';
  return `Saved value ${withUnit(shownValue(row, saved), row.unit)} is not in use: ${why}.`;
}

/** Whether "Use the server's value" has something to clear: a value in use or one only stored. */
export const resettable = (row: SettingRow) => row.source === 'here' || (row.saved ?? null) !== null;

/** Whether a 409 says the setting changed since the page was read. */
export const isStale = (err: unknown) => (err as ApiAnswerError | null)?.status === 409;

const restarts = (row: SettingRow) => row.applies === 'restart' && row.running !== undefined && row.running !== null;
/** Whether a setting that applies after a restart holds a value the running server does not use yet. */
export const waitsForRestart = (row: SettingRow) =>
  restarts(row) && String(row.value).toLowerCase() !== String(row.running).toLowerCase();
/** The sentence under a setting that waits for a restart; empty for any other. */
export const restartNote = (row: SettingRow) =>
  waitsForRestart(row)
    ? `At the next start: ${withUnit(shownValue(row, row.value), row.unit)}. Running now: ${withUnit(shownValue(row, row.running ?? null), row.unit)}. Applies after a restart.`
    : '';
/** What a setting that applies after a restart says while nothing waits; empty for any other. */
export const appliesText = (row: SettingRow) => (restarts(row) && !waitsForRestart(row) ? 'Applies after a restart.' : '');

/** The sentence after a save (a value that waits for a restart says so in the row's own note). */
export const savedText = (row: SettingRow, changed: boolean) =>
  changed ? `Saved: ${withUnit(shownValue(row, row.value), row.unit)}.` : 'That was already the saved value.';
/** The sentence after "Use the server's value". */
export const resetText = (row: SettingRow, changed: boolean) =>
  changed
    ? `Back to the server's value: ${withUnit(shownValue(row, row.value), row.unit)}.`
    : `This already uses the server's value: ${withUnit(shownValue(row, row.value), row.unit)}.`;

/** A group with this many rows or more shows its main rows and folds the rest. */
export const FOLD_AT = 13;

export interface SettingGroup { id: string; label: string; rows: SettingRow[] }
export interface SettingCard { id: string; label: string; groups: SettingGroup[] }

/** A card's or group's label as an address segment and an element id: lower case words joined by dashes. */
export const slug = (label: string) => label.toLowerCase().replace(/[^a-z0-9]+/g, '-').replace(/^-|-$/g, '');

/** The rows as cards and groups, in the order the server sent them (it is the order the screen shows). */
export function cardsOf(rows: SettingRow[]): SettingCard[] {
  const cards: SettingCard[] = [];
  for (const row of rows) {
    const cardLabel = row.card || 'Settings';
    const groupLabel = row.group || 'Other';
    let card = cards.find((c) => c.label === cardLabel);
    if (!card) cards.push((card = { id: slug(cardLabel), label: cardLabel, groups: [] }));
    let group = card.groups.find((g) => g.label === groupLabel);
    if (!group) card.groups.push((group = { id: `${card.id}.${slug(groupLabel)}`, label: groupLabel, rows: [] }));
    group.rows.push(row);
  }
  return cards;
}

const noun = (n: number, one: string, many: string) => `${n.toLocaleString('en-US')} ${n === 1 ? one : many}`;

/** A group's header line in words, leaving out a zero count. */
export function groupSummary(rows: SettingRow[]): string {
  const here = rows.filter((r) => r.source === 'here').length;
  const server = rows.filter((r) => r.source === 'server').length;
  const restart = rows.filter(waitsForRestart).length;
  return [
    noun(rows.length, 'setting', 'settings'),
    here && `${here} changed here`,
    server && `${server} set on the server`,
    restart && `${restart} waiting for a restart`,
  ]
    .filter(Boolean)
    .map((part) => `${part}.`)
    .join(' ');
}

/** The line under a card's title while some of its settings wait for a restart; empty when none does. */
export function cardRestartText(rows: SettingRow[]): string {
  const count = rows.filter(waitsForRestart).length;
  if (count === 0) return '';
  return count === 1
    ? '1 setting waits for a restart. It is marked below.'
    : `${noun(count, 'setting', 'settings')} wait for a restart. They are marked below.`;
}

/** Whether a row stays out of sight while its group's advanced rows are folded (one waiting for a restart never). */
const folds = (r: SettingRow) => r.advanced === true && !waitsForRestart(r);
/** What a long group shows when its advanced rows are folded: the main rows and any that wait for a restart; a short
 * group shows every row. */
export const shownRows = (rows: SettingRow[], advancedOpen: boolean) =>
  rows.length < FOLD_AT || advancedOpen ? rows : rows.filter((r) => !folds(r));
export const advancedCount = (rows: SettingRow[]) => (rows.length < FOLD_AT ? 0 : rows.filter(folds).length);

/** Whether a switch's value says off, as the server reads it: false, or a word that says no. */
const isOff = (value: SettingValue) =>
  typeof value === 'string' ? ['', '0', 'false', 'no', 'off'].includes(value.trim().toLowerCase()) : !value;

/** The sentences under a row whose switch is off, in the server's words: the knob stays editable. A switch with a row
 * of its own is read from that row in `rows` (the page's current value, so a save changes the sentence at once; for a
 * switch that applies after a restart, the value running now); one without keeps the server's word. */
export function parentNotes(row: SettingRow, rows: SettingRow[] = []): string[] {
  return (row.depends_on ?? []).flatMap((p) => {
    const own = p.own ? rows.find((r) => r.key === p.key) : undefined;
    if (!(own ? isOff(restarts(own) ? (own.running ?? null) : own.value) : !p.on)) return [];
    if (!p.own) return [`Needs ${p.label}, which is set on the server${p.env ? ` (${p.env})` : ''}.`];
    // a restart switch saved on but still running off: the radio shows On, so "while it is off" would read wrong
    return own && restarts(own) && !isOff(own.value)
      ? [`No effect until the restart: "${p.label}" is saved as on but still runs off.`]
      : [`No effect while "${p.label}" is off.`];
  });
}

/** How far a row is indented under switches that have a row in the same group (`rows` is that group): 0 for a row
 * with none, 2 at most. A switch in another group, or one with no row, adds no level. */
export function indentOf(row: SettingRow, rows: SettingRow[]): number {
  let level = 0;
  let at = row;
  while (level < 2) {
    const parent = (at.depends_on ?? []).map((p) => rows.find((r) => r.key === p.key)).find((r) => r !== undefined);
    if (!parent) break;
    level += 1;
    at = parent;
  }
  return level;
}

/** The words of the choices that are not plain English; any other word is shown as it is, capitalised. */
const CHOICE_WORDS: Record<string, string> = {
  auto: 'Automatic', true: 'Always', false: 'Never', line: 'Line by line', blob: 'Whole text', off: 'Off',
  trace: 'Record only', on: 'On', geometric: 'Geometric', power_law: 'Power law', seed_relative: 'Relative to the start',
  quantile: 'By quantile', raw: 'Raw score', max: 'Best path', sat: 'Saturating sum', noisy_or: 'Noisy OR',
  shadow: 'Watch only',
  tag: 'Short tag', named: 'Quote the older fact', ordinal: 'Stated later', recency: 'Learned last',
  heuristic: 'By counting lines',
};
export const choiceText = (word: string) => CHOICE_WORDS[word] ?? word.replace(/_/g, ' ').replace(/^./, (c) => c.toUpperCase());

export const TITLE = 'Settings';
export const SUBTITLE = 'Change how Nous works. Most changes apply at once. A few say they wait for a restart.';
export const OFF_TEXT =
  "Set NOUS_AUTONOMY_SETTINGS_ENABLED=true on the server to change these settings here. Until then every setting is the server's own value.";
export const KILL_SWITCH_TITLE = 'Saved values are ignored on this server.';
export const KILL_SWITCH_TEXT =
  "NOUS_SETTINGS_OVERRIDES_IGNORED is on, so every setting uses the server's value and saving here is off. Turn it off on the server to use saved values again.";
export const STALE_TEXT =
  'This setting was changed elsewhere since the page was read. The page now shows its current value; save again to replace it.';
export const RESET_LABEL = "Use the server's value";
