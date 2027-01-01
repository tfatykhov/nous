import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { readFileSync } from 'node:fs';
import { join } from 'node:path';
import { render, screen, fireEvent, waitFor, cleanup, within } from '@testing-library/svelte';
import Settings from './Settings.svelte';
import { initRouter } from '../lib/router';
import { change } from '../lib/testing/autonomyFixtures';
import {
  FOLD_AT, advancedCount, cardsOf, choiceText, groupSummary, indentOf, isChosen, parentNotes, resetText, savedText, shownRows, slug,
  type SettingParent, type SettingRow,
} from '../lib/settings';

// Settings to UI, Phase 2 (the recall card): the screen's cards and groups, the fold of a long group, the knobs under
// their switches and the choice control, over the rows nous/api/autonomy_routes.py `setting_row` answers with. Every
// value is made up.

type Call = { url: string; method: string; body: unknown };
let calls: Call[] = [];
let rows: SettingRow[] = [];

function install() {
  vi.stubGlobal('fetch', vi.fn(async (url: string, init: RequestInit = {}) => {
    const method = init.method ?? 'GET';
    const body = typeof init.body === 'string' ? JSON.parse(init.body) : undefined;
    calls.push({ url, method, body });
    if (method === 'GET') return new Response(JSON.stringify({ enabled: true, loaded: true, kill_switch: false, settings: rows }));
    const key = decodeURIComponent(url.split('/').pop() ?? '');
    const found = rows.find((r) => r.key === key) as SettingRow;
    return new Response(JSON.stringify({ enabled: true, changed: true, setting: { ...found, value: (body as { value: never }).value, source: 'here' } }));
  }));
}

function row(key: string, over: Partial<SettingRow> = {}): SettingRow {
  return {
    key, env: `NOUS_${key.toUpperCase()}`, label: `Label of ${key}`, help: `What ${key} does.`, type: 'int', choices: null,
    low: 1, high: 100, unit: 'things', value: 5, server_value: 5, default: 5, source: 'default', applies: 'at_once',
    last_change: null, saved: null, card: 'Card A', group: 'Group one', depends_on: [], advanced: false, ...over,
  };
}
const parent = (key: string, label: string, on: boolean, own = true, env?: string): SettingParent => ({ key, label, on, own, env });
const SWITCH = (key: string, over: Partial<SettingRow> = {}) =>
  row(key, { type: 'bool', low: null, high: null, unit: '', value: false, server_value: false, default: false, ...over });
const group = (card: string, label: string, n: number, over: Partial<SettingRow> = {}) =>
  Array.from({ length: n }, (_, i) => row(`${slug(label)}_${i}`, { card, group: label, label: `${label} number ${i}`, ...over }));

const toggle = (title: string) => screen.getByRole('button', { name: new RegExp(`^${title}`) });
const expanded = (title: string) => toggle(title).getAttribute('aria-expanded');

beforeEach(() => {
  calls = [];
  rows = [];
  location.hash = '';
  install();
  initRouter();
});
afterEach(() => { cleanup(); vi.unstubAllGlobals(); });

describe('Settings: cards', () => {
  beforeEach(() => {
    rows = [row('a_one', { label: 'A first' }), row('b_one', { card: 'Card B', group: 'Group two', label: 'B first' })];
  });

  it('shows one card at a time, with a link for each card when there is more than one', async () => {
    render(Settings);
    const nav = await screen.findByRole('navigation', { name: 'Settings cards' });
    expect(within(nav).getAllByRole('link').map((a) => a.textContent)).toEqual(['Card A', 'Card B']);
    expect(within(nav).getByRole('link', { name: 'Card A' }).getAttribute('aria-current')).toBe('page');
    expect(screen.getByRole('heading', { level: 2, name: 'Card A' })).toBeTruthy();
    expect(screen.queryByRole('heading', { level: 3, name: /Group two/ })).toBeNull();
    expect(within(nav).getByRole('link', { name: 'Card B' }).getAttribute('href')).toBe('#/settings/card-b');
  });

  it('the address names the card, and an unknown card says so', async () => {
    location.hash = '#/settings/card-b';
    initRouter();
    render(Settings);
    expect(await screen.findByRole('heading', { level: 2, name: 'Card B' })).toBeTruthy();
    expect(screen.queryByRole('heading', { level: 3, name: /Group one/ })).toBeNull();
    cleanup();
    location.hash = '#/settings/nothing';
    initRouter();
    render(Settings);
    expect((await screen.findByText(/No settings card is named/)).textContent).toContain("'nothing'.");
    expect(screen.queryByRole('heading', { level: 2, name: 'Card A' })).toBeNull();
  });

  it('one card has no card links', async () => {
    rows = [row('a_one')];
    render(Settings);
    await screen.findByRole('heading', { level: 2, name: 'Card A' });
    expect(screen.queryByRole('navigation', { name: 'Settings cards' })).toBeNull();
  });
});

describe('Settings: groups', () => {
  it('start closed, say what they hold in words, and open and close from the heading', async () => {
    rows = [row('a', { source: 'here' }), row('b', { source: 'server' }), row('c', { source: 'server' }), row('d')];
    render(Settings);
    const summary = await screen.findByText('4 settings. 1 changed here. 2 set on the server.');
    expect(summary).toBeTruthy();
    expect(expanded('Group one')).toBe('false');
    const panel = document.getElementById('set-gb.card-a.group-one') as HTMLElement;
    expect(panel.hidden).toBe(true);
    await fireEvent.click(toggle('Group one'));
    expect(expanded('Group one')).toBe('true');
    expect(panel.hidden).toBe(false);
    expect(within(panel).getByLabelText('Label of a')).toBeTruthy();
    await fireEvent.click(toggle('Group one'));
    expect(panel.hidden).toBe(true);
  });

  it('keep what is open across a refresh and a save, and what was typed in a closed group', async () => {
    rows = [row('a'), ...group('Card A', 'Group two', 2)];
    render(Settings);
    await fireEvent.click(await screen.findByRole('button', { name: /^Group one/ }));
    await fireEvent.input(screen.getByLabelText('Label of a'), { target: { value: '9' } });
    await fireEvent.click(toggle('Group one'));
    await fireEvent.click(toggle('Group two'));
    await fireEvent.click(screen.getByRole('button', { name: 'Refresh' }));
    await waitFor(() => expect(calls.filter((c) => c.method === 'GET')).toHaveLength(2));
    expect(expanded('Group two')).toBe('true');
    expect(expanded('Group one')).toBe('false');
    await fireEvent.click(toggle('Group one'));
    expect((screen.getByLabelText('Label of a') as HTMLInputElement).value).toBe('9');
  });

  it('a group of 12 shows every row, one of 13 shows its main rows and folds the rest', async () => {
    rows = [
      ...group('Card A', 'Short', FOLD_AT - 1, { advanced: true }),
      ...group('Card A', 'Long', 5),
      ...group('Card A', 'Long', 8).map((r) => ({ ...r, key: `${r.key}_adv`, label: `${r.label} advanced`, advanced: true })),
    ];
    render(Settings);
    await fireEvent.click(await screen.findByRole('button', { name: /^Short/ }));
    expect(screen.getAllByText(/^Short number/)).toHaveLength(12);
    await fireEvent.click(toggle('Long'));
    expect(screen.getAllByText(/^Long number \d$/)).toHaveLength(5);
    expect(screen.queryByText(/advanced$/)).toBeNull();
    const more = screen.getByRole('button', { name: 'Show the 8 advanced settings' });
    expect(more.getAttribute('aria-expanded')).toBe('false');
    await fireEvent.click(more);
    expect(screen.getAllByText(/advanced$/)).toHaveLength(8);
    await fireEvent.click(screen.getByRole('button', { name: 'Hide the advanced settings' }));
    expect(screen.queryByText(/advanced$/)).toBeNull();
  });

  it('a save does not move rows between main and advanced', async () => {
    rows = [...group('Card A', 'Long', 12), row('knob', { group: 'Long', label: 'The knob', advanced: true })];
    render(Settings);
    await fireEvent.click(await screen.findByRole('button', { name: /^Long/ }));
    expect(screen.queryByText('The knob')).toBeNull();
    await fireEvent.input(screen.getByLabelText('Long number 0'), { target: { value: '7' } });
    await fireEvent.click(screen.getByRole('button', { name: 'Save Long number 0' }));
    await screen.findByText('Saved: 7 things.');
    expect(screen.queryByText('The knob')).toBeNull();
    expect(screen.getByRole('button', { name: 'Show the 1 advanced setting' })).toBeTruthy();
  });
});

describe('Settings: knobs under a switch', () => {
  const rowOf = (label: string) => screen.getByText(label, { selector: '.label' }).closest('li') as HTMLElement;

  it('a knob is indented under its switch, stays editable and says when the switch is off', async () => {
    rows = [
      SWITCH('spread', { label: 'Follow links', depends_on: [] }),
      row('depth', { label: 'Hops', depends_on: [parent('spread', 'Follow links', false)] }),
      row('floor', { label: 'Weakest kept', depends_on: [parent('depth', 'Hops', true)] }),
      row('lone', { label: 'Query rewriting', depends_on: [parent('query_expansion_enabled', 'Query expansion', false, false)] }),
    ];
    render(Settings);
    await fireEvent.click(await screen.findByRole('button', { name: /^Group one/ }));
    expect(rowOf('Follow links').className).toContain('indent-0');
    expect(rowOf('Hops').className).toContain('indent-1');
    expect(rowOf('Weakest kept').className).toContain('indent-2');
    expect(within(rowOf('Hops')).getByText('No effect while "Follow links" is off.')).toBeTruthy();
    expect((within(rowOf('Hops')).getByLabelText('Hops') as HTMLInputElement).disabled).toBe(false);
    expect(within(rowOf('Weakest kept')).queryByText(/No effect/)).toBeNull();
    expect(within(rowOf('Query rewriting')).getByText('Needs Query expansion, which is set on the server.')).toBeTruthy();
  });

  it('the sentence under a knob follows its switch at once, and the parent sentence is part of what the control says', async () => {
    // mutant: the sentence read from the answer that came with the knob, so it stays after the switch is turned on
    rows = [
      SWITCH('spread', { label: 'Follow links' }),
      row('depth', { label: 'Hops', depends_on: [parent('spread', 'Follow links', false)] }),
    ];
    render(Settings);
    await fireEvent.click(await screen.findByRole('button', { name: /^Group one/ }));
    const hops = screen.getByLabelText('Hops');
    expect(hops.getAttribute('aria-describedby')?.split(' ')[0]).toBe('set-p.depth');
    expect(document.getElementById('set-p.depth')?.textContent).toContain('No effect while "Follow links" is off.');
    await fireEvent.click(screen.getByRole('radio', { name: 'On' }));
    await screen.findByText('Saved: On.');
    expect(screen.queryByText(/No effect while/)).toBeNull();
    expect(screen.getByLabelText('Hops').getAttribute('aria-describedby')).toBe('set-d.depth set-f.depth');
  });

  it('a choice shows each word as a radio and saves the word picked', async () => {
    rows = [row('mode', { label: 'How links are found', type: 'choice', choices: ['auto', 'true', 'false'], low: null, high: null, unit: '', value: 'auto' })];
    render(Settings);
    await fireEvent.click(await screen.findByRole('button', { name: /^Group one/ }));
    const radios = screen.getAllByRole('radio') as HTMLInputElement[];
    expect(radios.map((r) => r.value)).toEqual(['auto', 'true', 'false']);
    expect(screen.getByRole('radio', { name: 'Automatic' })).toBeTruthy();
    expect((screen.getByRole('radio', { name: 'Automatic' }) as HTMLInputElement).checked).toBe(true);
    await fireEvent.click(screen.getByRole('radio', { name: 'Never' }));
    expect(await screen.findByText('Saved: Never.')).toBeTruthy();
    expect(calls.find((c) => c.method === 'PUT')).toMatchObject({ url: '/autonomy/settings/mode', body: { value: 'false', expected: null } });
    expect((screen.getByRole('radio', { name: 'Never' }) as HTMLInputElement).checked).toBe(true);
  });
});

describe('Settings: the style rules a class test cannot see', () => {
  const css = readFileSync(join(__dirname, 'Settings.svelte'), 'utf-8');

  it('the indent rules are more specific than the row rule that sets its padding', () => {
    // mutant: `.indent-1` alone loses to `.row { padding }` and no knob is indented
    expect(css).toMatch(/\.row\.indent-1 \{ padding-left: 1\.25rem; \}/);
    expect(css).toMatch(/\.row\.indent-2 \{ padding-left: 2\.5rem; \}/);
  });

  it('the word picked of a choice has a selected style, before the On tint so On keeps its own', () => {
    // mutant: only .opt-on.on and .opt-off.on exist, so a choice shows no selection
    const generic = css.indexOf('.opt.on {');
    expect(generic).toBeGreaterThan(-1);
    expect(generic).toBeLessThan(css.indexOf('.opt-on.on {'));
  });
});

describe('Settings: the pure parts', () => {
  const a = row('a', { depends_on: [parent('p', 'Switch', false)], source: 'here' });
  const p = SWITCH('p');

  it('slug and card order', () => {
    expect(slug('Models, turns and tools')).toBe('models-turns-and-tools');
    const cards = cardsOf([row('x'), row('y', { card: 'Card B', group: 'G' }), row('z', { group: 'Group two' })]);
    expect(cards.map((c) => c.label)).toEqual(['Card A', 'Card B']);
    expect(cards[0].groups.map((g) => [g.id, g.rows.map((r) => r.key)])).toEqual([['card-a.group-one', ['x']], ['card-a.group-two', ['z']]]);
    expect(cardsOf([row('old', { card: undefined, group: undefined })])[0]).toMatchObject({ label: 'Settings', groups: [{ label: 'Other' }] });
  });

  it('the summary leaves out a zero count', () => {
    expect(groupSummary([p])).toBe('1 setting.');
    expect(groupSummary([a, row('b', { source: 'server' }), row('c', { source: 'server' })])).toBe('3 settings. 1 changed here. 2 set on the server.');
  });

  it('the fold shows main rows only from 13 rows on', () => {
    const short = group('A', 'S', FOLD_AT - 1, { advanced: true });
    const long = [...group('A', 'L', FOLD_AT - 1), row('adv', { advanced: true })];
    expect(shownRows(short, false)).toHaveLength(FOLD_AT - 1);
    expect(advancedCount(short)).toBe(0);
    expect(shownRows(long, false)).toHaveLength(FOLD_AT - 1);
    expect(shownRows(long, true)).toHaveLength(FOLD_AT);
    expect(advancedCount(long)).toBe(1);
    // a row that waits for a restart is never folded away, nor counted in "Show the N advanced settings"
    const waiting = row('w', { advanced: true, applies: 'restart', value: 60, running: 30 });
    expect(shownRows([...long, waiting], false).map((r) => r.key)).toContain('w');
    expect(advancedCount([...long, waiting])).toBe(1);
    expect(shownRows([...long, { ...waiting, value: 30 }], false).map((r) => r.key)).not.toContain('w');
  });

  it('indent is the depth of the switches, two at most', () => {
    const b = row('b', { depends_on: [parent('a', 'A', true)] });
    const c = row('c', { depends_on: [parent('b', 'B', true)] });
    const d = row('d', { depends_on: [parent('c', 'C', true)] });
    const all = [p, a, b, c, d];
    expect([p, a, b, c, d].map((r) => indentOf(r, all))).toEqual([0, 1, 2, 2, 2]);
    expect(indentOf(row('s', { depends_on: [parent('server', 'S', false, false)] }), all)).toBe(0); // no row, no level
    expect(indentOf(row('o', { depends_on: [parent('elsewhere', 'E', true)] }), all)).toBe(0); // another group's switch
  });

  it('notes name an off switch by its words, and a server switch as set on the server', () => {
    expect(parentNotes(a)).toEqual(['No effect while "Switch" is off.']);
    expect(parentNotes(row('s', { depends_on: [parent('q', 'Query expansion', false, false), parent('r', 'On one', true)] }))).toEqual([
      'Needs Query expansion, which is set on the server.',
    ]);
    expect(parentNotes(row('none'))).toEqual([]);
    expect(parentNotes({ ...row('old'), depends_on: undefined })).toEqual([]);
  });

  it('a switch with a row is read from the rows as they are now, not from the answer that came with the knob', () => {
    // mutant: the sentence taken from `on`, so it stays after the owner turned the switch on (and is missing after off)
    const knob = row('k', { depends_on: [parent('p', 'Switch', false)] });
    expect(parentNotes(knob, [SWITCH('p', { value: true }), knob])).toEqual([]);
    const on = row('k', { depends_on: [parent('p', 'Switch', true)] });
    expect(parentNotes(on, [SWITCH('p', { value: false }), on])).toEqual(['No effect while "Switch" is off.']);
    expect(parentNotes(on, [row('p', { type: 'choice', value: 'False' }), on])).toHaveLength(1);
    expect(parentNotes(on, [row('p', { type: 'choice', value: 'auto' }), on])).toEqual([]);
  });

  it('a server switch names its environment variable', () => {
    const lone = row('s', { depends_on: [parent('q', 'Query expansion', false, false, 'NOUS_QUERY_EXPANSION_ENABLED')] });
    expect(parentNotes(lone)).toEqual(['Needs Query expansion, which is set on the server (NOUS_QUERY_EXPANSION_ENABLED).']);
  });

  it('a choice is compared in lower case and its words are used in the saved sentences', () => {
    const mode = row('mode', { type: 'choice', choices: ['auto', 'true'], value: 'AUTO', unit: '' });
    expect(isChosen(mode, 'auto')).toBe(true);
    expect(isChosen(mode, 'true')).toBe(false);
    expect(savedText({ ...mode, value: 'true' }, true)).toBe('Saved: Always.');
    expect(resetText({ ...mode, value: 'auto' }, true)).toBe("Back to the server's value: Automatic.");
  });

  it('choice words', () => {
    expect(choiceText('power_law')).toBe('Power law');
    expect(choiceText('auto')).toBe('Automatic');
    expect(choiceText('shadow')).toBe('Watch only');
    expect(choiceText('watch_only')).toBe('Watch only');
    expect(choiceText('off')).toBe('Off');
    expect(choiceText('other_word')).toBe('Other word');
  });
});
