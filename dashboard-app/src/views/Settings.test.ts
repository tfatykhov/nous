import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { render, screen, fireEvent, waitFor, cleanup, within } from '@testing-library/svelte';
import Settings from './Settings.svelte';
import { change } from '../lib/testing/autonomyFixtures';
import {
  SUBTITLE, appliesText, cardRestartText, choiceText, groupSummary, parentNotes, resetText, restartNote, savedText,
  settingRangeText, sourceText, typedNumber, valueText, waitsForRestart, type SettingRow, type SettingsAnswer,
} from '../lib/settings';

// Settings to UI, Phase 1a: the Settings screen over GET, PUT and DELETE /autonomy/settings. The fixtures have the
// shapes nous/api/autonomy_routes.py `setting_row` answers with; every value is made up.

type Answer = [number, unknown];
type Call = { url: string; method: string; body: unknown };
let calls: Call[] = [];
let handlers: Record<string, (body: unknown) => Answer | Promise<Answer>> = {};

function install() {
  vi.stubGlobal('fetch', vi.fn(async (url: string, init: RequestInit = {}) => {
    const method = init.method ?? 'GET';
    const body = typeof init.body === 'string' ? JSON.parse(init.body) : undefined;
    calls.push({ url, method, body });
    const handler = handlers[`${method} ${url}`];
    const [status, payload] = handler ? await handler(body) : [500, { error: `unexpected ${method} ${url}` }];
    return new Response(JSON.stringify(payload), { status });
  }));
}

function row(over: Partial<SettingRow> = {}): SettingRow {
  return {
    key: 'cross_encoder_max_candidates', env: 'NOUS_CROSS_ENCODER_MAX_CANDIDATES', label: 'Results the reranker reorders',
    help: 'How many search results the reranker reads.', type: 'int', choices: null, low: 1, high: 200, unit: 'results',
    value: 30, server_value: 30, default: 30, source: 'default', applies: 'at_once', last_change: null, saved: null, ...over,
  };
}
const MMR = (over: Partial<SettingRow> = {}) => row({
  key: 'mmr_enabled', env: 'NOUS_MMR_ENABLED', label: 'Spread out similar results', help: 'Drops near-duplicates.',
  type: 'bool', low: null, high: null, unit: '', value: false, server_value: false, default: false, ...over,
});
const DROP = (over: Partial<SettingRow> = {}) => row({
  key: 'relevance_drop_ratio', env: 'NOUS_RELEVANCE_DROP_RATIO', label: 'Score drop that cuts the rest', help: '',
  type: 'float', low: 0, high: 1, unit: '', value: 0.5, server_value: 0.5, default: 0.5, source: 'server', ...over,
});
const HERE = () => row({ value: 80, source: 'here', saved: 80, last_change: change({ id: 41, key: 'cross_encoder_max_candidates', new: 80 }) });

let rows: SettingRow[] = [];
function serve(over: Partial<SettingsAnswer> = {}) {
  handlers['GET /autonomy/settings'] = () => [200, { enabled: true, loaded: true, kill_switch: false, settings: rows, ...over }];
}

/** Renders the screen and opens every group (they start closed). */
async function shown() {
  render(Settings);
  for (const toggle of await screen.findAllByRole('button', { expanded: false })) await fireEvent.click(toggle);
}

const rowOf = (label: string) => screen.getByText(label, { selector: '.label' }).closest('li') as HTMLElement;
const sent = (method: string) => calls.filter((c) => c.method === method);
const reads = () => calls.filter((c) => c.method === 'GET').length;

beforeEach(() => {
  calls = [];
  handlers = {};
  install();
  rows = [HERE(), MMR(), DROP()];
  serve();
});
afterEach(() => { cleanup(); vi.unstubAllGlobals(); });

describe('Between the Nouses', () => {
  it('stays hidden without protected connections', async () => {
    await shown();
    expect(screen.queryByText('Between the Nouses')).toBeNull();
  });

  it('shows per-connection choices and restricts invited users to phone consent', async () => {
    const person = { id: 'other', name: 'Blue', state: 'connected' as const, version: 1, date: '2026-01-02',
      mode: 'ask' as const, invited: true, notice: '', items: [] };
    const shared = { pending: null, people: [person], paused: false };
    serve({ sharing: shared });
    handlers['POST /autonomy/sharing'] = () => [200, { ...shared, paused: true }];
    render(Settings);
    expect((await screen.findByLabelText('Decides itself') as HTMLInputElement).disabled).toBe(true);
    await fireEvent.click(screen.getByRole('button', { name: 'Pause everything' }));
    expect(await screen.findByText('All exchanges are paused.')).toBeTruthy();
    expect(sent('POST')[0].body).toEqual({ action: 'mode', mode: 'pause' });
  });

  it('pairs by explicit address, displays quoted text and asks before disconnecting', async () => {
    const empty = { pending: null, people: [], paused: false };
    const item = { id: 'one', time: '2026-01-02', text: '<b>Gate opens at noon</b>', outgoing: false,
      topic: 't', reason: 'Coordinate a plan', kind: 'message', tokens: 2, status: 'received' };
    const person = { id: 'p', name: 'Blue', items: [item], state: 'connected', version: 1, date: item.time };
    serve({ sharing: empty });
    handlers['POST /autonomy/sharing'] = () => [200, { ...empty, people: [person] }];
    render(Settings);
    await fireEvent.click(await screen.findByText('Connect another Nous'));
    await fireEvent.input(screen.getByLabelText('Person’s name'), { target: { value: 'Blue' } });
    await fireEvent.input(screen.getByLabelText(/private HTTPS address/), { target: { value: 'https://blue.test' } });
    await fireEvent.click(screen.getByRole('button', { name: 'Show a code' }));
    expect(await screen.findByText(item.text)).toBeTruthy();
    await fireEvent.click(screen.getByRole('button', { name: 'Disconnect' }));
    expect(sent('POST')).toHaveLength(1);
    handlers['POST /autonomy/sharing'] = () => [200, empty];
    await fireEvent.click(screen.getByRole('button', { name: 'Disconnect Blue' }));
    expect(sent('POST').map(c => c.body)).toEqual([
      { action: 'offer', name: 'Blue', address: 'https://blue.test', setup: 'neither' },
      { action: 'disconnect', connection: 'p' },
    ]);
  });
});

describe('Settings: the list', () => {
  it('shows each row with its help, range and where its value comes from, in words', async () => {
    await shown();
    expect(screen.getByRole('heading', { level: 1, name: 'Settings' })).toBeTruthy();
    expect(await screen.findByRole('heading', { level: 2, name: 'Settings' })).toBeTruthy();
    const here = rowOf('Results the reranker reorders');
    expect(within(here).getByText('From 1 to 200 results')).toBeTruthy();
    expect(within(here).getByText('How many search results the reranker reads.')).toBeTruthy();
    expect(within(here).getByText("Set here. The server's value is 30 results.")).toBeTruthy();
    expect(within(here).getByRole('button', { name: "Use the server's value for Results the reranker reorders" })).toBeTruthy();
    expect((within(here).getByLabelText('Results the reranker reorders') as HTMLInputElement).value).toBe('80');
    const server = rowOf('Score drop that cuts the rest');
    expect(within(server).getByText('From 0 to 1')).toBeTruthy();
    expect(within(server).getByText('Set on the server, by NOUS_RELEVANCE_DROP_RATIO.')).toBeTruthy();
    expect(within(server).queryByRole('button', { name: /Use the server's value/ })).toBeNull();
    const byDefault = rowOf('Spread out similar results');
    expect(within(byDefault).getByText('Default.')).toBeTruthy();
    expect((within(byDefault).getByRole('radio', { name: 'Off' }) as HTMLInputElement).checked).toBe(true);
    expect(within(byDefault).queryByText(/^From /)).toBeNull();
  });

  it('leads to the Models page with a button, also while the settings cannot be read', async () => {
    handlers['GET /autonomy/settings'] = () => [200, { enabled: false }];
    render(Settings);
    expect((await screen.findByRole('link', { name: 'Choose models' })).getAttribute('href')).toBe('#/settings/models');
  });

  it('says the store is off, or could not be read, as the Limits screen does', async () => {
    handlers['GET /autonomy/settings'] = () => [200, { enabled: false }];
    render(Settings);
    expect(await screen.findByText('Autonomy settings are off on this server.')).toBeTruthy();
    cleanup();
    handlers['GET /autonomy/settings'] = () => [200, { enabled: true, loaded: false, message: 'The saved settings could not be read.' }];
    render(Settings);
    expect(await screen.findByText('The saved settings could not be read.')).toBeTruthy();
    expect(screen.queryByRole('heading', { level: 3 })).toBeNull();
  });
});

describe('Settings: saving', () => {
  it.each(['dream_model', 'wide_choice_model'])('shows an unavailable %s and saves a connected one', async (key) => {
    const choice = row({ key, label: 'Dream model', type: 'choice',
      value: 'gone', choices: ['desk/tiny', 'spare/large'] });
    rows = [choice];
    handlers['PUT /autonomy/settings/' + key] = () =>
      [200, { enabled: true, changed: true, setting: { ...choice, value: 'desk/tiny' } }];
    await shown();
    const select = await screen.findByLabelText('Dream model') as HTMLSelectElement;
    expect(select.options[0].disabled).toBe(true);
    await fireEvent.change(select, { target: { value: 'desk/tiny' } });
    expect(sent('PUT')[0].body).toMatchObject({ value: 'desk/tiny' });
  });

  it('a number sends its value and the id of the change read, then takes the row from the answer', async () => {
    handlers['PUT /autonomy/settings/cross_encoder_max_candidates'] = (body) => {
      const value = (body as { value: number }).value;
      return [200, { enabled: true, changed: true, setting: { ...HERE(), value, last_change: change({ id: 42, new: value }) } }];
    };
    await shown();
    const input = (await screen.findByLabelText('Results the reranker reorders')) as HTMLInputElement;
    await fireEvent.input(input, { target: { value: '120' } });
    await fireEvent.click(screen.getByRole('button', { name: 'Save Results the reranker reorders' }));
    expect(await screen.findByText('Saved: 120 results.')).toBeTruthy();
    expect(sent('PUT')[0]).toMatchObject({ url: '/autonomy/settings/cross_encoder_max_candidates', body: { value: 120, expected: 41 } });
    expect(input.value).toBe('120');
    // the next save names the change the answer brought, with no read in between
    await fireEvent.input(input, { target: { value: '90' } });
    await fireEvent.keyDown(input, { key: 'Enter' });
    await screen.findByText('Saved: 90 results.');
    expect(sent('PUT')[1].body).toEqual({ value: 90, expected: 42 });
    expect(reads()).toBe(1);
  });

  it('a read that started before a save came back does not undo the save', async () => {
    handlers['PUT /autonomy/settings/cross_encoder_max_candidates'] = (body) => {
      const value = (body as { value: number }).value;
      return [200, { enabled: true, changed: true, setting: { ...HERE(), value, saved: value, last_change: change({ id: 42, new: value }) } }];
    };
    await shown();
    const input = (await screen.findByLabelText('Results the reranker reorders')) as HTMLInputElement;
    // Refresh: the read holds the page as it was (80, change 41) and answers only after the save
    const old = { enabled: true, loaded: true, kill_switch: false, settings: [HERE(), MMR(), DROP()] };
    let land: (answer: Answer) => void = () => {};
    handlers['GET /autonomy/settings'] = () => new Promise<Answer>((resolve) => { land = resolve; });
    await fireEvent.click(screen.getByRole('button', { name: 'Refresh' }));
    await waitFor(() => expect(reads()).toBe(2));
    await fireEvent.input(input, { target: { value: '120' } });
    await fireEvent.click(screen.getByRole('button', { name: 'Save Results the reranker reorders' }));
    await screen.findByText('Saved: 120 results.');
    land([200, old]);
    await waitFor(() => expect(screen.getByRole('button', { name: 'Refresh' }).hasAttribute('disabled')).toBe(false));
    expect(input.value).toBe('120');
    await fireEvent.input(input, { target: { value: '90' } });
    await fireEvent.click(screen.getByRole('button', { name: 'Save Results the reranker reorders' }));
    await screen.findByText('Saved: 90 results.');
    expect(sent('PUT')[1].body).toEqual({ value: 90, expected: 42 });
    // a read that starts after the save shows the server again
    serve();
    await fireEvent.click(screen.getByRole('button', { name: 'Refresh' }));
    await waitFor(() => expect(input.value).toBe('80'));
  });

  it('a switch sends true or false, and a float a number; expected is null when nothing was changed yet', async () => {
    handlers['PUT /autonomy/settings/mmr_enabled'] = () => [200, { enabled: true, changed: true, setting: MMR({ value: true, source: 'here' }) }];
    handlers['PUT /autonomy/settings/relevance_drop_ratio'] = () => [200, { enabled: true, changed: true, setting: DROP({ value: 0.35, source: 'here' }) }];
    await shown();
    await fireEvent.click(await screen.findByRole('radio', { name: 'On' }));
    expect(await screen.findByText('Saved: On.')).toBeTruthy();
    expect(sent('PUT')[0].body).toEqual({ value: true, expected: null });
    const drop = screen.getByLabelText('Score drop that cuts the rest');
    await fireEvent.input(drop, { target: { value: '0.35' } });
    await fireEvent.click(screen.getByRole('button', { name: 'Save Score drop that cuts the rest' }));
    expect(await screen.findByText('Saved: 0.35.')).toBeTruthy();
    expect(sent('PUT')[1].body).toEqual({ value: 0.35, expected: null });
  });

  it('a 400 shows the sentence by the row and keeps what was typed', async () => {
    handlers['PUT /autonomy/settings/cross_encoder_max_candidates'] = () =>
      [400, { error: 'Results the reranker reorders must be from 1 to 200 (results).' }];
    await shown();
    const input = (await screen.findByLabelText('Results the reranker reorders')) as HTMLInputElement;
    await fireEvent.input(input, { target: { value: '500' } });
    await fireEvent.click(screen.getByRole('button', { name: 'Save Results the reranker reorders' }));
    const alert = await within(rowOf('Results the reranker reorders')).findByRole('alert');
    expect(alert.textContent).toBe('Results the reranker reorders must be from 1 to 200 (results).');
    expect(input.value).toBe('500');
  });

  it('a 409 reads the page again, says the setting changed elsewhere and keeps what was typed', async () => {
    handlers['PUT /autonomy/settings/cross_encoder_max_candidates'] = () => {
      rows = [row({ value: 60, source: 'here', last_change: change({ id: 50, new: 60 }) }), MMR(), DROP()];
      return [409, { error: 'This setting changed since the page was read.' }];
    };
    await shown();
    const input = (await screen.findByLabelText('Results the reranker reorders')) as HTMLInputElement;
    await fireEvent.input(input, { target: { value: '120' } });
    await fireEvent.click(screen.getByRole('button', { name: 'Save Results the reranker reorders' }));
    expect(await screen.findByText(/This setting was changed elsewhere since the page was read\./)).toBeTruthy();
    expect(reads()).toBe(2);
    expect(input.value).toBe('120');
    handlers['PUT /autonomy/settings/cross_encoder_max_candidates'] = () => [200, { enabled: true, changed: true, setting: HERE() }];
    await fireEvent.click(screen.getByRole('button', { name: 'Save Results the reranker reorders' }));
    await waitFor(() => expect(sent('PUT')).toHaveLength(2));
    expect(sent('PUT')[1].body).toEqual({ value: 120, expected: 50 });
  });

  it('"Use the server\'s value" sends DELETE with the id read', async () => {
    handlers['DELETE /autonomy/settings/cross_encoder_max_candidates'] = () =>
      [200, { enabled: true, changed: true, setting: row({ last_change: change({ id: 43, new: null }) }) }];
    await shown();
    await fireEvent.click(await screen.findByRole('button', { name: "Use the server's value for Results the reranker reorders" }));
    expect(await screen.findByText("Back to the server's value: 30 results.")).toBeTruthy();
    expect(sent('DELETE')[0]).toMatchObject({ url: '/autonomy/settings/cross_encoder_max_candidates', body: { expected: 41 } });
    const after = rowOf('Results the reranker reorders');
    expect(within(after).getByText('Default.')).toBeTruthy();
    expect(within(after).queryByRole('button', { name: /Use the server's value/ })).toBeNull();
  });

  it('the kill switch says saved values are ignored and turns saving off, but not the reset of a stored value', async () => {
    // as the server sends it then: the stored value is not in use, so the row is not "here"
    rows = [row({ saved: 80, last_change: change({ id: 41, new: 80 }) }), MMR(), DROP()];
    serve({ kill_switch: true });
    await shown();
    expect(await screen.findByText('Saved values are ignored on this server.')).toBeTruthy();
    const unused = rowOf('Results the reranker reorders');
    expect(within(unused).getByText('Default.')).toBeTruthy();
    expect(within(unused).getByText('Saved value 80 results is not in use: saved values are ignored on this server.')).toBeTruthy();
    expect((screen.getByLabelText('Results the reranker reorders') as HTMLInputElement).disabled).toBe(true);
    expect((screen.getByRole('button', { name: 'Save Results the reranker reorders' }) as HTMLButtonElement).disabled).toBe(true);
    expect((screen.getByRole('radio', { name: 'On' }) as HTMLInputElement).disabled).toBe(true);
    expect((screen.getByRole('button', { name: "Use the server's value for Results the reranker reorders" }) as HTMLButtonElement).disabled).toBe(false);
  });
});

describe('Settings: a stored value not in use', () => {
  it('says it was not accepted at start, and "Use the server\'s value" clears it', async () => {
    rows = [row({ saved: 500, last_change: change({ id: 41, new: 500 }) }), MMR({ saved: true, source: 'server' }), DROP()];
    handlers['DELETE /autonomy/settings/cross_encoder_max_candidates'] = () =>
      [200, { enabled: true, changed: true, setting: row({ last_change: change({ id: 44, new: null }) }) }];
    await shown();
    const unused = await screen.findByText('Saved value 500 results is not in use: it was not accepted at start, see the server log.');
    expect(unused).toBeTruthy();
    expect(within(rowOf('Spread out similar results')).getByText('Saved value On is not in use: it was not accepted at start, see the server log.')).toBeTruthy();
    expect(within(rowOf('Score drop that cuts the rest')).queryByText(/is not in use/)).toBeNull();
    await fireEvent.click(screen.getByRole('button', { name: "Use the server's value for Results the reranker reorders" }));
    await screen.findByText("Back to the server's value: 30 results.");
    expect(sent('DELETE')[0].body).toEqual({ expected: 41 });
    expect(screen.queryByText(/Saved value 500/)).toBeNull();
  });

  it('a row without the field (an older server) shows no such line', async () => {
    const old = row();
    delete old.saved;
    rows = [old];
    await shown();
    await screen.findByText('Default.');
    expect(screen.queryByText(/is not in use/)).toBeNull();
    expect(screen.queryByRole('button', { name: /Use the server's value/ })).toBeNull();
  });
});

// A setting that applies after a restart: `value` is what the next start uses, `running` what runs now.
const SWEEP = (over: Partial<SettingRow> = {}) => row({
  key: 'decision_sweep_interval', env: 'NOUS_DECISION_SWEEP_INTERVAL', label: 'Time between decision reviews', help: '',
  low: 60, high: 604800, unit: 'seconds', value: 3600, server_value: 3600, default: 3600, applies: 'restart', running: 3600,
  card: 'What Nous stores', group: 'Working memory and decisions', ...over,
});
const ADMIT = (over: Partial<SettingRow> = {}) => MMR({
  key: 'admission_control_enabled', env: 'NOUS_ADMISSION_CONTROL_ENABLED', label: 'Score facts before keeping them',
  applies: 'restart', value: true, running: true, card: 'What Nous stores', group: 'Facts: what is kept', ...over,
});

describe('Settings: a setting that applies after a restart', () => {
  it('says so, and while its saved value waits names both values; the group and the card count it', async () => {
    rows = [SWEEP(), ADMIT({ value: false, source: 'here', saved: false })];
    serve();
    await shown();
    expect(within(rowOf('Time between decision reviews')).getByText('Applies after a restart.')).toBeTruthy();
    expect(within(rowOf('Score facts before keeping them')).getByText('At the next start: Off. Running now: On. Applies after a restart.')).toBeTruthy();
    expect(screen.getByText('1 setting waits for a restart. It is marked below.')).toBeTruthy();
    expect(screen.getByText('1 setting. 1 changed here. 1 waiting for a restart.')).toBeTruthy();
    // the control shows the saved value, not the running one
    expect((document.getElementById('set-admission_control_enabled-off') as HTMLInputElement).checked).toBe(true);
    expect(screen.getByText(SUBTITLE)).toBeTruthy();
  });

  it('a save says what was saved once, and the answer row says what runs', async () => {
    rows = [SWEEP()];
    serve();
    handlers['PUT /autonomy/settings/decision_sweep_interval'] = () =>
      [200, { enabled: true, changed: true, setting: SWEEP({ value: 600, source: 'here', saved: 600, last_change: change({ id: 7, new: 600 }) }) }];
    await shown();
    const input = (await screen.findByLabelText('Time between decision reviews')) as HTMLInputElement;
    await fireEvent.input(input, { target: { value: '600' } });
    await fireEvent.click(screen.getByRole('button', { name: 'Save Time between decision reviews' }));
    expect(await screen.findByText('Saved: 600 seconds.')).toBeTruthy();
    expect(screen.getByText('At the next start: 600 seconds. Running now: 3,600 seconds. Applies after a restart.')).toBeTruthy();
    expect(screen.getByText('1 setting waits for a restart. It is marked below.')).toBeTruthy();
  });

  it('saved back to the running value, the note clears; a reset names the next start, not a save', async () => {
    rows = [SWEEP({ value: 600, source: 'here', saved: 600, running: 120, last_change: change({ id: 7, new: 600 }) })];
    serve();
    handlers['PUT /autonomy/settings/decision_sweep_interval'] = () =>
      [200, { enabled: true, changed: true, setting: SWEEP({ value: 120, source: 'here', saved: 120, running: 120, last_change: change({ id: 8, new: 120 }) }) }];
    handlers['DELETE /autonomy/settings/decision_sweep_interval'] = () =>
      [200, { enabled: true, changed: true, setting: SWEEP({ running: 120, last_change: change({ id: 9, new: null }) }) }];
    await shown();
    const here = rowOf('Time between decision reviews');
    expect(within(here).getByText('At the next start: 600 seconds. Running now: 120 seconds. Applies after a restart.')).toBeTruthy();
    const input = (await screen.findByLabelText('Time between decision reviews')) as HTMLInputElement;
    await fireEvent.input(input, { target: { value: '120' } });
    await fireEvent.click(screen.getByRole('button', { name: 'Save Time between decision reviews' }));
    expect(await screen.findByText('Saved: 120 seconds.')).toBeTruthy();
    expect(within(rowOf('Time between decision reviews')).queryByText(/At the next start/)).toBeNull();
    expect(within(rowOf('Time between decision reviews')).getByText('Applies after a restart.')).toBeTruthy();
    expect(screen.queryByText(/marked below/)).toBeNull();
    // the server's value (3,600) is not what runs (120): the row names both, and says nothing was saved
    await fireEvent.click(screen.getByRole('button', { name: "Use the server's value for Time between decision reviews" }));
    expect(await screen.findByText("Back to the server's value: 3,600 seconds.")).toBeTruthy();
    expect(screen.getByText('At the next start: 3,600 seconds. Running now: 120 seconds. Applies after a restart.')).toBeTruthy();
    expect(screen.queryByText(/^Saved: 3,600/)).toBeNull();
  });

  it('a knob under a restart switch reads the running value: saved on but running off has no effect yet', async () => {
    const knob = (over: Partial<SettingRow> = {}) => row({
      key: 'admission_threshold', label: 'Score a fact needs', low: 0, high: 1, unit: '', type: 'float', value: 0.55,
      server_value: 0.55, default: 0.55, applies: 'restart', running: 0.55, card: 'What Nous stores', group: 'Facts: what is kept',
      depends_on: [{ key: 'admission_control_enabled', label: 'Score facts before keeping them', on: false, own: true }], ...over,
    });
    rows = [ADMIT({ value: true, running: false, source: 'here', saved: true }), knob()];
    serve();
    await shown();
    expect(within(rowOf('Score a fact needs')).getByText('No effect until the restart: "Score facts before keeping them" is saved as on but still runs off.')).toBeTruthy();
    cleanup();
    rows = [ADMIT({ value: false, running: true, source: 'here', saved: false }), knob()];
    serve();
    await shown();
    expect(within(rowOf('Score a fact needs')).queryByText(/No effect/)).toBeNull();
  });

  it('the control is described by the line that says it applies after a restart', async () => {
    rows = [SWEEP()];
    serve();
    await shown();
    const input = (await screen.findByLabelText('Time between decision reviews')) as HTMLInputElement;
    const ids = (input.getAttribute('aria-describedby') ?? '').split(' ');
    expect(ids).toContain('set-a.decision_sweep_interval');
    expect(document.getElementById('set-a.decision_sweep_interval')?.textContent).toBe('Applies after a restart.');
    expect(ids.every((id) => document.getElementById(id) !== null || id.startsWith('set-d.'))).toBe(true);
  });

  it('a row waiting for a restart stays in sight while its group folds the advanced rows', async () => {
    const group = { card: 'What Nous stores', group: 'Working memory and decisions' };
    rows = [
      ...Array.from({ length: 12 }, (_, i) => row({ key: `k${i}`, label: `Main ${i}`, ...group })),
      row({ key: 'adv', label: 'Folded one', advanced: true, ...group }),
      SWEEP({ value: 600, source: 'here', saved: 600, advanced: true }),
    ];
    serve();
    render(Settings);
    await fireEvent.click(await screen.findByRole('button', { name: /Working memory and decisions/ }));
    expect(within(rowOf('Time between decision reviews')).getByText(/At the next start: 600 seconds/)).toBeTruthy();
    expect(screen.queryByText('Folded one')).toBeNull();
    expect(screen.getByRole('button', { name: 'Show the 1 advanced setting' })).toBeTruthy();
  });

  it('words: waiting compares the server words in lower case; a knob reads the running value of its restart switch', () => {
    expect(waitsForRestart(SWEEP())).toBe(false);
    expect(waitsForRestart(SWEEP({ value: 60 }))).toBe(true);
    expect(waitsForRestart(row({ value: 60, running: 30 }))).toBe(false); // applies at once: never waits
    expect(waitsForRestart(SWEEP({ value: 60, running: null }))).toBe(false); // an older server sends no running value
    expect(waitsForRestart(row({ type: 'choice', applies: 'restart', value: 'On', running: 'on' }))).toBe(false);
    expect(restartNote(SWEEP())).toBe('');
    // running (120) differs from the server's value (3,600): the note must read `running`, not `server_value`
    expect(restartNote(SWEEP({ running: 120 }))).toBe('At the next start: 3,600 seconds. Running now: 120 seconds. Applies after a restart.');
    expect(appliesText(SWEEP())).toBe('Applies after a restart.');
    expect(appliesText(SWEEP({ value: 60 }))).toBe('');
    expect(appliesText(row())).toBe('');
    expect(savedText(SWEEP({ value: 600 }), true)).toBe('Saved: 600 seconds.'); // the row's note says it waits
    expect(savedText(SWEEP(), true)).toBe('Saved: 3,600 seconds.'); // saved back to what runs: nothing waits
    expect(resetText(SWEEP({ running: 120 }), true)).toBe("Back to the server's value: 3,600 seconds.");
    expect(resetText(SWEEP(), true)).toBe("Back to the server's value: 3,600 seconds.");
    expect(groupSummary([SWEEP({ value: 60 }), SWEEP({ key: 'b' })])).toBe('2 settings. 1 waiting for a restart.');
    expect(cardRestartText([SWEEP()])).toBe('');
    expect(cardRestartText([SWEEP({ value: 60 }), ADMIT({ value: false })])).toBe('2 settings wait for a restart. They are marked below.');
    const knob = row({ key: 'admission_threshold', depends_on: [{ key: 'admission_control_enabled', label: 'Score facts before keeping them', on: true, own: true }] });
    // saved on but still running off: the knob has no effect yet; saved off but running on: it still works
    expect(parentNotes(knob, [ADMIT({ value: true, running: false }), knob])).toEqual(['No effect until the restart: "Score facts before keeping them" is saved as on but still runs off.']);
    expect(parentNotes(knob, [ADMIT({ value: false, running: false }), knob])).toEqual(['No effect while "Score facts before keeping them" is off.']);
    expect(parentNotes(knob, [ADMIT({ value: false, running: true }), knob])).toEqual([]);
    expect(choiceText('ordinal')).toBe('Stated later');
    expect(choiceText('heuristic')).toBe('By counting lines');
  });
});

describe('Settings: words', () => {
  it('a number is sent only for a plain decimal; anything else as typed', () => {
    expect(typedNumber(' 0.25 ')).toBe(0.25);
    expect(typedNumber('120')).toBe(120);
    expect(typedNumber('-1')).toBe(-1);
    expect(typedNumber('.5')).toBe(0.5);
    expect(typedNumber('1.')).toBe(1);
    expect(typedNumber('.')).toBe('.');
    expect(typedNumber('')).toBe('');
    expect(typedNumber('1e3')).toBe('1e3');
    expect(typedNumber('0,5')).toBe('0,5');
  });
  it('values, ranges and sources', () => {
    expect(valueText(true)).toBe('On');
    expect(valueText(0.05)).toBe('0.05');
    expect(valueText(86400)).toBe('86,400');
    expect(settingRangeText(DROP({ low: 0.01 }))).toBe('From 0.01 to 1');
    expect(settingRangeText(MMR())).toBe('');
    expect(sourceText(MMR({ source: 'here', value: true }))).toBe("Set here. The server's value is Off.");
  });
});
