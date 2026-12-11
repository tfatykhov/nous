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
  /** What the readers use now. */
  value: SettingValue;
  /** From the environment, or the default. */
  server_value: SettingValue;
  default: SettingValue;
  source: SettingSource;
  /** A machine word (`at_once`), never shown as it is. */
  applies: string;
  /** Its newest change; its id is what a save or a reset sends as `expected`. */
  last_change: Change | null;
  /** The value stored for it, null when none. Stored but not `here`: the readers do not use it. */
  saved?: SettingValue;
}

/** `kill_switch`: the server ignores every saved value (NOUS_SETTINGS_OVERRIDES_IGNORED). */
export interface SettingsAnswer {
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

/** "From 1 to 200 results", "From 0 to 1"; empty for a setting without a range. */
export const settingRangeText = (row: SettingRow) =>
  row.low === null || row.high === null ? '' : withUnit(`From ${valueText(row.low)} to ${valueText(row.high)}`, row.unit);

/** Where the value comes from, in words; a value set here names the server's value beside it. */
export function sourceText(row: SettingRow): string {
  if (row.source === 'here') return `Set here. The server's value is ${withUnit(valueText(row.server_value), row.unit)}.`;
  if (row.source === 'server') return `Set on the server, by ${row.env}.`;
  return 'Default.';
}

/** A stored value the readers do not use, and why; empty when there is none. */
export function unusedText(row: SettingRow, killSwitch: boolean): string {
  const saved = row.saved ?? null;
  if (saved === null || row.source === 'here') return '';
  const why = killSwitch ? 'saved values are ignored on this server' : 'it was not accepted at start, see the server log';
  return `Saved value ${withUnit(valueText(saved), row.unit)} is not in use: ${why}.`;
}

/** Whether "Use the server's value" has something to clear: a value in use or one only stored. */
export const resettable = (row: SettingRow) => row.source === 'here' || (row.saved ?? null) !== null;

/** Whether a 409 says the setting changed since the page was read. */
export const isStale = (err: unknown) => (err as ApiAnswerError | null)?.status === 409;

/** The sentence after a save. */
export const savedText = (row: SettingRow, changed: boolean) =>
  changed ? `Saved: ${withUnit(valueText(row.value), row.unit)}.` : 'That was already the saved value.';
/** The sentence after "Use the server's value". */
export const resetText = (row: SettingRow, changed: boolean) =>
  changed
    ? `Back to the server's value: ${withUnit(valueText(row.value), row.unit)}.`
    : `This already uses the server's value: ${withUnit(valueText(row.value), row.unit)}.`;

export const TITLE = 'Settings';
export const LIST_TITLE = 'Recall tuning';
export const SUBTITLE = 'How Nous searches and ranks what it remembers. A change applies at once, without a restart.';
export const OFF_TEXT =
  "Set NOUS_AUTONOMY_SETTINGS_ENABLED=true on the server to change these settings here. Until then every setting is the server's own value.";
export const KILL_SWITCH_TITLE = 'Saved values are ignored on this server.';
export const KILL_SWITCH_TEXT =
  "NOUS_SETTINGS_OVERRIDES_IGNORED is on, so every setting uses the server's value and saving here is off. Turn it off on the server to use saved values again.";
export const STALE_TEXT =
  'This setting was changed elsewhere since the page was read. The page now shows its current value; save again to replace it.';
export const RESET_LABEL = "Use the server's value";
