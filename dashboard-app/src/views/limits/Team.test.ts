import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { render, screen, fireEvent, waitFor, cleanup, within } from '@testing-library/svelte';
import Limits from '../Limits.svelte';
import { initRouter } from '../../lib/router';
import { change, limitRow, limitsAnswer } from '../../lib/testing/autonomyFixtures';
import { TEAM_LIMIT_KEYS, TEAM_LIMITS_HINT, TEAM_LIMITS_TITLE } from '../../lib/autonomy_settings';
import {
  BUILTIN_TYPES, CRITIC, MODELS, READER, SCOUT, STARTING_SETS, TOOLS, reviewModelRow, reviewRow, typesRow, checkModelRow, readOnlyRow, listRow, checkRow, fileModelRow, coordinatorRow, modeRow, modelsRow, role, roleText, rolesRow, setsRow, teamAnswer,
} from '../../lib/testing/teamFixtures';
import {
  TOOL_USE_TITLE, checksText, clashText, diffLines, modelsInUse, roleText as roleWords, rolesSorted, setNameProblem, teamChangeLine,
  type Roles, type TeamAnswer, type TeamRow,
} from '../../lib/team_settings';
import { TEAM_TOOLS_NOTE } from '../../lib/goals';

// The Team tab over the /autonomy routes: the stand-in server answers as nous/api/autonomy_routes.py does, saves what it
// is sent, refuses a set that mixes with 400 and a save from an older page with 409, and asks for a confirmation when a
// role is added without one.

type Answer = [number, unknown];
let calls: { method: string; url: string; body: unknown }[] = [];
let handlers: Record<string, (body: unknown) => Answer> = {};
let team: TeamAnswer;
/** The limits as the server lists them: one that is no team's, and the six of teams. */
const NUMBERS = [limitRow(), ...[...TEAM_LIMIT_KEYS].reverse().map((key) => limitRow({ key, label: `Label of ${key}`, value: 3 }))];
const ASK = 'A task may then be given this skill as its role.';
const TEAM_ASK = 'A goal may then be worked on by several members at the same time, within its budget, without asking you.';
const SKIP_ASK = 'What the coordinator writes in a brief may then go online unchecked.';
const MOVED = 'This setting has changed since the page was read.';

function save(key: string) {
  return (body: unknown): Answer => {
    const { value, confirm, expected } = body as { value: TeamRow['value']; confirm: boolean; expected: number | null };
    const row = team.entries!.find((r) => r.key === key) as TeamRow;
    if (expected !== (row.last_change?.id ?? null)) return [409, { error: MOVED }];
    if (key === 'coordinator_mode' && value === 'on' && !confirm) return [409, { error: TEAM_ASK, needs_confirm: true }];
    if (key === 'goal_resource_mode' && value === 'on' && !confirm) return [409, { error: 'Authorize standing access?', needs_confirm: true }];
    if (key === 'team_formation_mode' && value === 'on' && !confirm) return [409, { error: 'Authorize automatic formation?', needs_confirm: true }];
    if (key === 'goal_auto_finish_mode' && value === 'on' && !confirm) return [409, { error: 'Authorize finishing without you?', needs_confirm: true }];
    if (key === 'team_repositories_mode' && value === 'on' && !confirm) return [409, { error: 'Authorize repositories?', needs_confirm: true }];
    if (key === 'team_online_shared_mode' && value === 'on' && !confirm) return [409, { error: 'Authorize a shared folder?', needs_confirm: true }];
    if (key === 'team_read_only_tools' && (value as string[]).some((n) => !(row.value as string[]).includes(n)) && !confirm) {
      return [409, { error: 'Calls of it then go ahead while a plan step waits.', needs_confirm: true }];
    }
    // Removing a private skill or a closed folder opens it; adding a public fact or a shareable folder opens one.
    if (['team_private_skills', 'team_public_facts', 'team_shareable_folders', 'team_closed_folders'].includes(key) && !confirm) {
      const [was, now] = [row.value as string[], value as string[]];
      const opens = ['team_private_skills', 'team_closed_folders'].includes(key) ? was.some((n) => !now.includes(n)) : now.some((n) => !was.includes(n));
      if (opens) return [409, { error: `That opens ${key}.`, needs_confirm: true }];
    }
    if (key === 'brief_check_mode' && value === 'skip' && !confirm) return [409, { error: SKIP_ASK, needs_confirm: true }];
    if (key === 'worker_personas') {
      const was = row.value as Roles;
      if (Object.entries(value as Roles).some(([k, v]) => was[k] !== v) && !confirm) return [409, { error: ASK, needs_confirm: true }];
      team.roles = team.roles!.map((r) => ({ ...r, approved_version: (value as Roles)[r.id] ?? null }));
    }
    const entry: TeamRow = { ...row, value, source: 'owner', last_change: change({ id: 41, key, label: row.label, old: row.value, new: value }) };
    team.entries = team.entries!.map((r) => (r.key === key ? entry : r));
    return [200, { enabled: true, changed: true, entry }];
  };
}

beforeEach(() => {
  calls = [];
  team = teamAnswer();
  handlers = {
    'GET /autonomy/team': () => [200, team],
    'GET /autonomy/log?kind=team': () => [200, { enabled: true, changes: [] }],
    'GET /autonomy/limits': () => [200, limitsAnswer(NUMBERS)],
    [`GET /autonomy/team/roles/${READER}`]: () => [200, roleText()],
    ...Object.fromEntries(['worker_options_mode', 'worker_models', 'worker_tool_sets', 'worker_personas', 'worker_member_types', 'coordinator_mode', 'team_formation_mode', 'goal_resource_mode', 'brief_check_mode', 'brief_check_model', 'file_analysis_model', 'goal_auto_finish_mode', 'team_online_shared_mode', 'team_read_only_tools', 'team_private_skills', 'team_public_facts', 'team_shareable_folders', 'team_closed_folders', 'team_repositories_mode'].map((k) => [`PUT /autonomy/entries/${k}`, save(k)])),
  };
  vi.stubGlobal('fetch', vi.fn(async (url: string, init: RequestInit = {}) => {
    const method = init.method ?? 'GET';
    const body = typeof init.body === 'string' ? JSON.parse(init.body) : undefined;
    calls.push({ method, url, body });
    const handler = handlers[`${method} ${url}`];
    const [status, payload] = handler ? handler(body) : [500, { error: `unexpected ${method} ${url}` }];
    return new Response(JSON.stringify(payload), { status });
  }));
  location.hash = '#/limits/team';
  initRouter();
});
afterEach(() => { cleanup(); vi.unstubAllGlobals(); });

const sent = (method: string) => calls.filter((c) => c.method === method).map((c) => [c.url, c.body]);
async function card(name: string) {
  return (await screen.findByRole('heading', { name })).closest('section') as HTMLElement;
}
const button = (where: HTMLElement, name: string | RegExp) => within(where).getByRole('button', { name });
async function show(over: Partial<TeamAnswer> = {}) {
  team = teamAnswer(over);
  render(Limits);
  return card('Tasks');
}

/** Let what is under way come through. */
const settle = async () => { for (let n = 0; n < 3; n++) await new Promise((resolve) => setTimeout(resolve, 0)); };
/** Counts each warning box put into the page from here on. */
function boxes() {
  let count = 0;
  const seen = new MutationObserver((records) => {
    for (const node of records.flatMap((r) => [...r.addedNodes])) {
      if (node instanceof HTMLElement && (node.matches('.moved') || node.querySelector('.moved'))) count += 1;
    }
  });
  seen.observe(document.body, { childList: true, subtree: true });
  return async () => { await settle(); seen.disconnect(); return count; };
}

describe('Team: the numbers of teams', () => {
  it('shows the six in their own group, in the screen\'s order, and no other limit', async () => {
    await show();
    const group = await card(TEAM_LIMITS_TITLE);
    expect(within(group).getByText(TEAM_LIMITS_HINT)).toBeTruthy();
    const labels = [...group.querySelectorAll('.label')].map((el) => el.textContent);
    expect(labels).toEqual(TEAM_LIMIT_KEYS.map((key) => `Label of ${key}`));
    expect(calls.some((c) => c.url === '/autonomy/log?kind=limits')).toBe(false);
  });

  it('saves one, and says the server\'s sentence when it is refused', async () => {
    await show();
    const group = await card(TEAM_LIMITS_TITLE);
    handlers['PUT /autonomy/limits/team_size_default'] = () => [400, { error: 'Members of a team must be 1 to 6.' }];
    await fireEvent.input(within(group).getByLabelText('Label of team_size_default'), { target: { value: '9' } });
    await fireEvent.click(button(group, 'Save Label of team_size_default'));
    expect(await within(group).findByText('Members of a team must be 1 to 6.')).toBeTruthy();
    expect(sent('PUT')[0][0]).toBe('/autonomy/limits/team_size_default');
  });

  it('says when they could not be read, with Retry', async () => {
    handlers['GET /autonomy/limits'] = () => [500, { error: 'the request could not be processed' }];
    await show();
    const line = await screen.findByText(/Could not load the numbers of teams/);
    handlers['GET /autonomy/limits'] = () => [200, limitsAnswer(NUMBERS)];
    await fireEvent.click(within(line).getByRole('button', { name: 'Retry' }));
    expect(await card(TEAM_LIMITS_TITLE)).toBeTruthy();
  });

  it('reads them again with the tab', async () => {
    await show();
    await card(TEAM_LIMITS_TITLE);
    const reads = () => calls.filter((c) => c.url === '/autonomy/limits').length;
    expect(reads()).toBe(1);
    await fireEvent.click(screen.getByRole('button', { name: 'Refresh' }));
    await waitFor(() => expect(reads()).toBe(2));
  });

  it('shows none while the server has no teams', async () => {
    await show({ entries: teamAnswer().entries!.filter((r) => r.key !== 'coordinator_mode') });
    expect(screen.queryByRole('heading', { name: TEAM_LIMITS_TITLE })).toBeNull();
  });
});

describe('Team: the switch', () => {
  it('is off, says what it does, and is set in one act', async () => {
    const section = await show();
    expect((document.getElementById('team-mode-off') as HTMLInputElement).checked).toBe(true);
    expect(within(section).getByText('Not changed yet.')).toBeTruthy();
    expect(within(section).queryByRole('button', { name: /Undo/ })).toBeNull();
    await fireEvent.click(document.getElementById('team-mode-on') as HTMLElement);
    await screen.findByText('On. New tasks may be given a role, a model and a tool list.');
    expect(sent('PUT')).toEqual([['/autonomy/entries/worker_options_mode', { value: 'on', confirm: false, expected: null }]]);
    expect((document.getElementById('team-mode-on') as HTMLInputElement).checked).toBe(true);
  });
  it('goes back to the saved word when the change is refused, with the reason', async () => {
    await show();
    handlers['PUT /autonomy/entries/worker_options_mode'] = () => [503, { error: 'The saved settings could not be read' }];
    await fireEvent.click(document.getElementById('team-mode-on') as HTMLElement);
    const said = await screen.findByRole('alert');
    expect(said.textContent).toBe('The saved settings could not be read.');
    await waitFor(() => expect(document.activeElement).toBe(said));
    expect((document.getElementById('team-mode-off') as HTMLInputElement).checked).toBe(true);
  });
  it('says when the server does not allow it', async () => {
    const section = await show({ hardening: false });
    expect(within(section).getByText(/NOUS_SUBTASK_HARDENING_ENABLED is off/)).toBeTruthy();
  });
});

describe('Team: undo', () => {
  it('undoes the last change of a row, and asks first when that loosens', async () => {
    const section = await show({ entries: [modeRow({ value: 'on', source: 'owner', last_change: change({ id: 12, key: 'worker_options_mode' }) }), modelsRow(), setsRow(), rolesRow()] });
    let asks = true;
    handlers['POST /autonomy/log/12/undo'] = (body) => {
      const confirmed = (body as { confirm: boolean }).confirm;
      if (asks && !confirmed) return [409, { error: 'This gives more.', needs_confirm: true }];
      asks = false;
      return [200, { enabled: true, changed: true }];
    };
    await fireEvent.click(button(section, /^Undo the last change/));
    const question = await within(section).findByRole('group', { name: 'This gives more.' });
    await waitFor(() => expect(document.activeElement).toBe(question));
    await fireEvent.keyDown(question, { key: 'Escape' });
    expect(within(section).queryByText('This gives more.')).toBeNull();
    await waitFor(() => expect(document.activeElement).toBe(button(section, /^Undo the last change/)));
    await fireEvent.click(button(section, /^Undo the last change/));
    await fireEvent.click(await within(section).findByRole('button', { name: 'Undo' }));
    await within(section).findByText('Undone.');
    expect(sent('POST')).toEqual([false, false, true].map((confirm) => ['/autonomy/log/12/undo', { confirm }]));
  });
  it('says so when the setting has changed since', async () => {
    const section = await show({ entries: [modeRow({ last_change: change({ id: 12 }) }), modelsRow(), setsRow(), rolesRow()] });
    handlers['POST /autonomy/log/12/undo'] = () => [409, { error: 'That setting has changed since, so this change cannot be undone.' }];
    await fireEvent.click(button(section, /^Undo the last change/));
    await within(section).findByText('That setting has changed since, so this change cannot be undone.');
  });
});

describe('Team: models', () => {
  it("shows the server's two until the owner has a list, and adding one keeps them", async () => {
    await show();
    const section = await card('Models for tasks');
    expect(within(section).getAllByText('Set on the server').length).toBe(2);
    expect(button(section, 'Add').hasAttribute('disabled')).toBe(true);
    const select = within(section).getByLabelText('Add a model') as HTMLSelectElement;
    expect([...select.options].map((o) => o.value)).toEqual(['', 'claude-haiku-5-5']);
    await fireEvent.change(select, { target: { value: 'claude-haiku-5-5' } });
    await fireEvent.click(button(section, 'Add'));
    await within(section).findByText('claude-haiku-5-5 added.');
    expect(sent('PUT')).toEqual([['/autonomy/entries/worker_models', { value: MODELS.map((m) => m.id), confirm: false, expected: null }]]);
    expect(within(section).queryByLabelText('Add a model')).toBeNull();
  });
  it('a model that was picked is added to the list it was picked from, or the owner is told', async () => {
    const both = ['claude-sonnet-5-5', 'claude-opus-5-5'];
    await show({ entries: [modeRow(), modelsRow({ value: both, source: 'owner', last_change: change({ id: 9, key: 'worker_models' }) }), setsRow(), rolesRow()] });
    const section = await card('Models for tasks');
    await fireEvent.change(within(section).getByLabelText('Add a model'), { target: { value: 'claude-haiku-5-5' } });
    team.entries = team.entries!.map((r) => (r.key === 'worker_models' ? { ...r, value: ['claude-opus-5-5'], last_change: change({ id: 10, key: r.key }) } : r));
    await fireEvent.click(screen.getByRole('button', { name: 'Refresh' }));
    await within(section).findByText('The list was changed after you picked a model. It is now claude-opus-5-5.');
    expect((within(section).getByLabelText('Add a model') as HTMLSelectElement).value).toBe('claude-haiku-5-5');
    expect(button(section, 'Add').hasAttribute('disabled')).toBe(true);
    await fireEvent.submit(section.querySelector('form.add') as HTMLFormElement);
    await within(section).findByText(MOVED);
    await fireEvent.click(button(section, 'Keep my change'));
    await waitFor(() => expect(document.activeElement).toBe(within(section).getByLabelText('Add a model')));
    await fireEvent.click(button(section, 'Add'));
    await within(section).findByText('claude-haiku-5-5 added.');
    expect(sent('PUT').map(([, body]) => body)).toEqual([9, 10].map((expected) => (
      { value: ['claude-opus-5-5', 'claude-haiku-5-5'], confirm: false, expected })));
  });
  it('a picked model stays picked while the page says for a moment that the settings are not loaded', async () => {
    await show();
    const section = await card('Models for tasks');
    await fireEvent.change(within(section).getByLabelText('Add a model'), { target: { value: 'claude-haiku-5-5' } });
    const loaded = handlers['GET /autonomy/team'];
    handlers['GET /autonomy/team'] = () => [200, { enabled: true, loaded: false, message: 'The saved settings could not be read.' }];
    await fireEvent.click(screen.getByRole('button', { name: 'Refresh' }));
    await waitFor(() => expect(screen.queryByRole('heading', { name: 'Models for tasks' })).toBeNull());
    handlers['GET /autonomy/team'] = loaded;
    await fireEvent.click(screen.getByRole('button', { name: 'Refresh' }));
    const again = await card('Models for tasks');
    expect((within(again).getByLabelText('Add a model') as HTMLSelectElement).value).toBe('claude-haiku-5-5');
    expect(button(again, 'Add').hasAttribute('disabled')).toBe(false);
  });
  it('a picked model that another tab added is no pick any more', async () => {
    await show();
    const section = await card('Models for tasks');
    await fireEvent.change(within(section).getByLabelText('Add a model'), { target: { value: 'claude-haiku-5-5' } });
    team.models = [...MODELS, { id: 'claude-x', note: '', configured: false }];
    team.entries = team.entries!.map((r) => (r.key === 'worker_models'
      ? { ...r, value: ['claude-haiku-5-5'], source: 'owner', last_change: change({ id: 10, key: r.key }) } : r));
    const added = boxes();
    await fireEvent.click(screen.getByRole('button', { name: 'Refresh' }));
    await within(section).findByText('Changed from the dashboard', { exact: false });
    expect((within(section).getByLabelText('Add a model') as HTMLSelectElement).value).toBe('');
    expect(within(section).getByRole('option', { name: 'Pick one', selected: true })).toBeTruthy();
    expect(within(section).queryByText(/after you picked a model/)).toBeNull();
    expect(await added()).toBe(0);
    await fireEvent.change(within(section).getByLabelText('Add a model'), { target: { value: 'claude-x' } });
    await fireEvent.click(button(section, 'Add'));
    await within(section).findByText('claude-x added.');
    expect(sent('PUT')[0][1]).toEqual({ value: ['claude-haiku-5-5', 'claude-x'], confirm: false, expected: 10 });
  });
  it('the model that reads files is saved from its select, and put back when refused', async () => {
    await show({ entries: [modeRow(), modelsRow(), setsRow(), rolesRow(), fileModelRow({ value: 'claude-old' })] });
    const section = await card('Models for tasks');
    const select = within(section).getByLabelText('Model that reads files') as HTMLSelectElement;
    expect([...select.options].map((o) => o.value)).toEqual(['claude-sonnet-5-5', 'claude-opus-5-5', 'claude-haiku-5-5', 'claude-old']);
    expect(select.value).toBe('claude-old');
    handlers['PUT /autonomy/entries/file_analysis_model'] = () => [409, { error: MOVED }];
    await fireEvent.change(select, { target: { value: 'claude-sonnet-5-5' } });
    expect(await within(section).findByText(MOVED)).toBeTruthy();
    expect(select.value).toBe('claude-old');
    handlers['PUT /autonomy/entries/file_analysis_model'] = save('file_analysis_model');
    await fireEvent.change(select, { target: { value: 'claude-sonnet-5-5' } });
    await waitFor(() => expect(sent('PUT').at(-1)).toEqual(
      ['/autonomy/entries/file_analysis_model', { value: 'claude-sonnet-5-5', confirm: false, expected: null }]));
    expect(teamChangeLine(change({ id: 1, key: 'file_analysis_model', label: 'L', old: null, new: 'claude-opus-5-5' }), []))
      .toContain('L: claude-haiku-5-5 to claude-opus-5-5');
    expect(teamChangeLine(change({ id: 2, key: 'team_repositories_mode', label: 'M', old: null, new: 'off' }), [])).toContain('M: On to Off');
  });
  it('removes one, never the last, and returns to the two', async () => {
    await show({ entries: [modeRow(), modelsRow({ value: ['claude-opus-5-5', 'claude-haiku-5-5'], source: 'owner' }), setsRow(), rolesRow()] });
    const section = await card('Models for tasks');
    handlers['DELETE /autonomy/entries/worker_models'] = () => {
      team.entries = team.entries!.map((r) => (r.key === 'worker_models' ? modelsRow() : r));
      return [200, { enabled: true, changed: true, entry: modelsRow() }];
    };
    await fireEvent.click(button(section, 'Remove claude-opus-5-5'));
    await within(section).findByText('claude-opus-5-5 removed.');
    expect(sent('PUT')).toEqual([['/autonomy/entries/worker_models', { value: ['claude-haiku-5-5'], confirm: false, expected: null }]]);
    expect(within(section).queryByRole('button', { name: /^Remove/ })).toBeNull();
    await fireEvent.click(button(section, "Use the server's two"));
    await waitFor(() => expect(within(section).getAllByText('Set on the server').length).toBe(2));
  });
});

describe('Team: tool sets', () => {
  it('names the tools in words, never by identifier', async () => {
    await show();
    const section = await card('Tool sets');
    expect(within(section).getByText('Read back a long result, Read a web page, Search the web')).toBeTruthy();
    for (const tool of TOOLS) expect(section.textContent).not.toContain(tool.name);
  });
  it('says the clash before a save and keeps the save off until one side is left', async () => {
    await show();
    const section = await card('Tool sets');
    await fireEvent.click(button(section, 'Edit the set memory'));
    await waitFor(() => expect(document.activeElement).toBe(document.getElementById('team-set-first')));
    const form = within(section).getByRole('form', { name: 'Edit the set memory' });
    expect(within(form).getByRole('group', { name: 'Reads private things' })).toBeTruthy();
    await fireEvent.click(within(form).getByLabelText('Search the web'));
    expect(within(form).getByRole('alert').textContent).toBe(
      'This set would both read private things (Read decisions, Read files, and Read memory) and send things out (Search the web). Keep one side.',
    );
    expect(button(form, 'Save set').hasAttribute('disabled')).toBe(true);
    await fireEvent.click(within(form).getByLabelText('Search the web'));
    await fireEvent.click(within(form).getByLabelText('Write files'));
    await fireEvent.click(button(form, 'Save set'));
    await within(section).findByText('The set memory is saved.');
    expect(sent('PUT')).toEqual([['/autonomy/entries/worker_tool_sets', {
      value: { ...STARTING_SETS, memory: ['list_decisions', 'read_file', 'recall_deep', 'write_file'] }, confirm: false, expected: null,
    }]]);
    await waitFor(() => expect(within(section).queryByRole('form')).toBeNull());
  });
  it('makes a set with a name that fits, and cancel returns to the button', async () => {
    await show();
    const section = await card('Tool sets');
    await fireEvent.click(button(section, 'New set'));
    const form = within(section).getByRole('form', { name: 'New set' });
    const name = within(form).getByLabelText('Name of the set');
    await waitFor(() => expect(document.activeElement).toBe(name));
    await fireEvent.input(name, { target: { value: 'memory' } });
    expect(within(form).getByText('There is already a set of that name.')).toBeTruthy();
    await fireEvent.input(name, { target: { value: 'reading' } });
    expect(button(form, 'Save set').hasAttribute('disabled')).toBe(true); // no tool yet
    await fireEvent.click(within(form).getByLabelText('Read files'));
    await fireEvent.click(button(form, 'Save set'));
    await within(section).findByText('The set reading is saved.');
    expect((sent('PUT')[0][1] as { value: Record<string, string[]> }).value.reading).toEqual(['read_file']);
    await fireEvent.click(await within(section).findByRole('button', { name: 'New set' }));
    await fireEvent.click(button(section, 'Cancel'));
    await waitFor(() => expect(document.activeElement).toBe(document.getElementById('team-new-set')));
  });
  it("keeps the edit open with the server's reason when it refuses", async () => {
    await show();
    const section = await card('Tool sets');
    handlers['PUT /autonomy/entries/worker_tool_sets'] = () => [400, { error: 'The set coding: Read files cannot be listed.' }];
    await fireEvent.click(button(section, 'Edit the set coding'));
    await fireEvent.click(button(section, 'Save set'));
    await within(section).findByText('The set coding: Read files cannot be listed.');
    expect(within(section).getByRole('form', { name: 'Edit the set coding' })).toBeTruthy();
  });
  it('says which set may not stand now, and its edit holds only what can be picked', async () => {
    const reason = 'The set old: one list cannot both read private things (Read files) and send things out (Search the web).';
    await show({
      entries: [modeRow(), modelsRow(), setsRow({ value: { ...STARTING_SETS, old: ['gone_tool', 'read_file', 'web_search'] }, source: 'owner' }), rolesRow()],
      skipped_sets: { old: reason },
    });
    const section = await card('Tool sets');
    expect(within(section).getByText(`${reason} A task that names this set is refused until you change it.`)).toBeTruthy();
    await fireEvent.click(button(section, 'Edit the set old'));
    const form = within(section).getByRole('form', { name: 'Edit the set old' });
    await fireEvent.click(within(form).getByLabelText('Read files'));
    await fireEvent.click(button(form, 'Save set'));
    await within(section).findByText('The set old is saved.');
    expect((sent('PUT')[0][1] as { value: Record<string, string[]> }).value.old).toEqual(['web_search']);
  });
  /** Another tab saved the sets: the stand-in server has them, the page does not yet. */
  function otherTab(value: Record<string, string[]>, id = 77) {
    team.entries = team.entries!.map((r) => (r.key === 'worker_tool_sets'
      ? { ...r, value, source: 'owner', last_change: change({ id, key: r.key }) } : r));
  }
  const bodies = () => sent('PUT').map(([, body]) => body as { value: Record<string, string[]>; expected: number | null });
  async function editCoding() {
    await show();
    const section = await card('Tool sets');
    await fireEvent.click(button(section, 'Edit the set coding'));
    await fireEvent.click(within(section).getByLabelText('Read memory'));
    return section;
  }
  it('a save from a page read before the sets moved is refused, and the draft is kept beside what is there now', async () => {
    const section = await editCoding();
    otherTab({ ...STARTING_SETS, theirs: ['web_fetch'] });
    await fireEvent.click(button(section, 'Save set'));
    await within(section).findByText(MOVED);
    expect(within(section).getByText('theirs')).toBeTruthy();
    expect(within(section).getByText('Another tool set was changed after you began to edit this one. Your draft is still here.')).toBeTruthy();
    expect((within(section).getByLabelText('Read memory') as HTMLInputElement).checked).toBe(true);
    expect(button(section, 'Save set').hasAttribute('disabled')).toBe(true);
    await fireEvent.click(button(section, 'Keep my change'));
    await waitFor(() => expect(document.activeElement).toBe(button(section, 'Save set')));
    await fireEvent.click(button(section, 'Save set'));
    await within(section).findByText('The set coding is saved.');
    expect(bodies().map((b) => b.expected)).toEqual([null, 77]);
    expect(bodies()[1].value).toEqual({ ...STARTING_SETS, theirs: ['web_fetch'], coding: ['read_file', 'recall_deep', 'write_file'] });
  });
  it('a refresh that brings another version of the set in edit shows it, and a save sends the change the edit was begun at', async () => {
    const section = await editCoding();
    otherTab({ ...STARTING_SETS, coding: ['write_file'] });
    await fireEvent.click(screen.getByRole('button', { name: 'Refresh' }));
    await within(section).findByText('The set coding was changed after you began to edit it. It now holds Write files. Your draft is still here: saving it replaces that.');
    expect((within(section).getByLabelText('Read memory') as HTMLInputElement).checked).toBe(true);
    expect(button(section, 'Save set').hasAttribute('disabled')).toBe(true);
    expect(button(section, 'Remove this set').hasAttribute('disabled')).toBe(true);
    await fireEvent.submit(within(section).getByRole('form', { name: 'Edit the set coding' }));
    await within(section).findByText(MOVED);
    expect(bodies().map((b) => b.expected)).toEqual([null]); // not 77, which the page has read since
    expect((team.entries![2].value as Record<string, string[]>).coding).toEqual(['write_file']);
    await fireEvent.click(button(section, 'Keep my change'));
    expect(within(section).queryByText(/after you began to edit/)).toBeNull();
    await fireEvent.click(button(section, 'Save set'));
    await within(section).findByText('The set coding is saved.');
    expect(bodies()[1].expected).toBe(77);
  });
  it('a removal of the set in edit, and a set that was removed in another tab, follow the same rule', async () => {
    const section = await editCoding();
    otherTab({ ...STARTING_SETS, coding: ['write_file'] });
    await fireEvent.click(button(section, 'Remove this set'));
    await within(section).findByText(MOVED);
    expect(bodies().map((b) => b.expected)).toEqual([null]);
    const { coding: _, ...rest } = STARTING_SETS;
    otherTab(rest, 78);
    await fireEvent.click(screen.getByRole('button', { name: 'Refresh' }));
    await within(section).findByText('The set coding was removed after you began to edit it. Your draft is still here: saving it makes the set again.');
    expect(within(section).queryByRole('button', { name: 'Remove this set' })).toBeNull();
    await fireEvent.click(button(section, 'Keep my change'));
    await fireEvent.click(button(section, 'Save set'));
    await within(section).findByText('The set coding is saved.');
    expect(bodies()[1]).toMatchObject({ expected: 78, value: { ...rest, coding: ['read_file', 'recall_deep', 'write_file'] } });
  });
  it('a new set follows the same rule', async () => {
    await show();
    const section = await card('Tool sets');
    await fireEvent.click(button(section, 'New set'));
    await fireEvent.input(within(section).getByLabelText('Name of the set'), { target: { value: 'reading' } });
    await fireEvent.click(within(section).getByLabelText('Read files'));
    otherTab({ ...STARTING_SETS, theirs: ['web_fetch'] });
    await fireEvent.click(screen.getByRole('button', { name: 'Refresh' }));
    await within(section).findByText(/^The tool sets were changed after you began this one/);
    await fireEvent.submit(within(section).getByRole('form', { name: 'New set' }));
    await within(section).findByText(MOVED);
    expect(bodies().map((b) => b.expected)).toEqual([null]);
    await fireEvent.click(button(section, 'Keep my change'));
    await fireEvent.click(button(section, 'Save set'));
    await within(section).findByText('The set reading is saved.');
    expect(bodies()[1]).toMatchObject({ expected: 77, value: { theirs: ['web_fetch'], reading: ['read_file'] } });
  });
  it('"Keep my change" of a draft that cannot be saved goes to its first box, or to the name of a new set', async () => {
    const section = await editCoding();
    const keep = async () => { // as a person does: the focus is on the button when it is pressed
      const pressed = await within(section).findByRole('button', { name: 'Keep my change' });
      pressed.focus();
      await fireEvent.click(pressed);
    };
    await fireEvent.click(within(section).getByLabelText('Search the web')); // mixes the two sides
    otherTab({ ...STARTING_SETS, coding: ['write_file'] });
    await fireEvent.click(screen.getByRole('button', { name: 'Refresh' }));
    await keep();
    await waitFor(() => expect(document.activeElement).toBe(document.getElementById('team-set-first')));
    await fireEvent.click(button(section, 'Cancel'));
    await fireEvent.click(await within(section).findByRole('button', { name: 'New set' }));
    otherTab(STARTING_SETS, 78);
    await fireEvent.click(screen.getByRole('button', { name: 'Refresh' }));
    await keep();
    await waitFor(() => expect(document.activeElement).toBe(document.getElementById('team-set-name')));
  });
  it('Cancel of a set that was removed in another tab goes to New set', async () => {
    const section = await editCoding();
    const { coding: _, ...rest } = STARTING_SETS;
    otherTab(rest);
    await fireEvent.click(screen.getByRole('button', { name: 'Refresh' }));
    await within(section).findByText(/^The set coding was removed/);
    await fireEvent.click(button(section, 'Cancel'));
    await waitFor(() => expect(document.activeElement).toBe(document.getElementById('team-new-set')));
    expect(within(section).queryByText('coding')).toBeNull();
  });
  it('an ordinary save puts no warning into the page', async () => {
    const section = await editCoding();
    const added = boxes();
    await fireEvent.click(button(section, 'Save set'));
    await within(section).findByText('The set coding is saved.');
    expect(await added()).toBe(0);
    expect(within(section).queryByRole('form')).toBeNull();
  });
  it('removes a set', async () => {
    await show();
    const section = await card('Tool sets');
    await fireEvent.click(button(section, 'Edit the set coding'));
    await fireEvent.click(button(section, 'Remove this set'));
    await within(section).findByText('The set coding is removed.');
    expect(Object.keys((sent('PUT')[0][1] as { value: object }).value).sort()).toEqual(['memory', 'research', 'writing']);
  });
});

describe('Team: member types', () => {
  const TYPES_URL = '/autonomy/entries/worker_member_types';
  it('shows each type in words, and an edit saves the whole type with its role and model', async () => {
    await show({ entries: [modeRow(), modelsRow(), setsRow(), rolesRow({ value: { [READER]: 1 } }), typesRow()], roles: [role({ approved_version: 1 })] });
    const section = await card('Member types');
    expect(within(section).getByText('Finds and reads pages on the web.')).toBeTruthy();
    expect(within(section).getByText('Tools: Read a web page, Search the web. Model claude-sonnet-5-5.')).toBeTruthy();
    expect(section.textContent).not.toContain('web_fetch');
    await fireEvent.click(button(section, 'Edit the type scout'));
    const form = within(section).getByRole('form', { name: 'Edit the type scout' });
    await waitFor(() => expect(document.activeElement).toBe(within(form).getByLabelText('What it does, in one sentence')));
    await fireEvent.input(within(form).getByLabelText('What it does, in one sentence'), { target: { value: ' Searches  the web. ' } });
    await fireEvent.change(within(form).getByLabelText('Role'), { target: { value: 'snow-reader' } });
    await fireEvent.change(within(form).getByLabelText('Model'), { target: { value: '' } });
    await fireEvent.click(within(form).getByLabelText('Read a web page'));
    await fireEvent.click(button(form, 'Save type'));
    await within(section).findByText('The type scout is saved.');
    expect(sent('PUT')).toEqual([[TYPES_URL, {
      value: { scout: { about: 'Searches the web.', tools: ['web_search'], role: 'snow-reader' } }, confirm: false, expected: null,
    }]]);
    await waitFor(() => expect(within(section).queryByRole('form')).toBeNull());
    expect(within(section).getByText('Tools: Search the web. Role snow-reader.')).toBeTruthy();
  });
  it('makes a new type from a tool set, says when it needs the sandbox, and refuses a mixed list before a save', async () => {
    await show();
    const section = await card('Member types');
    await fireEvent.click(button(section, 'New type'));
    const form = within(section).getByRole('form', { name: 'New type' });
    await fireEvent.input(within(form).getByLabelText('Name of the type'), { target: { value: 'scout' } });
    expect(within(form).getByText('There is already a type of that name.')).toBeTruthy();
    await fireEvent.input(within(form).getByLabelText('Name of the type'), { target: { value: 'a_b' } });
    expect(within(form).getByText(/digits or -/)).toBeTruthy();
    await fireEvent.input(within(form).getByLabelText('Name of the type'), { target: { value: 'coder' } });
    await fireEvent.change(within(form).getByLabelText('Start from a tool set'), { target: { value: 'coding' } });
    expect((within(form).getByLabelText('Read files') as HTMLInputElement).checked).toBe(true);
    expect(button(form, 'Save type').hasAttribute('disabled')).toBe(true); // no sentence yet
    await fireEvent.input(within(form).getByLabelText('What it does, in one sentence'), { target: { value: 'Builds and runs code.' } });
    await fireEvent.click(within(form).getByLabelText('Search the web'));
    expect(within(form).getByRole('alert').textContent).toContain('This type would both read private things (Read files)');
    expect(button(form, 'Save type').hasAttribute('disabled')).toBe(true);
    await fireEvent.click(within(form).getByLabelText('Search the web'));
    await fireEvent.click(within(form).getByLabelText('Run a program in the sandbox'));
    // A plain note, not a warning.
    const note = within(form).getByText('Needs a goal with the sandbox.');
    expect([note.classList.contains('state'), note.classList.contains('warn')]).toEqual([true, false]);
    await fireEvent.click(button(form, 'Save type'));
    await within(section).findByText('The type coder is saved.');
    expect((sent('PUT')[0][1] as { value: object }).value).toEqual({
      ...SCOUT, coder: { about: 'Builds and runs code.', tools: ['box_run', 'read_file', 'write_file'] },
    });
    const notes = within(section).getAllByText('Needs a goal with the sandbox.');
    expect(notes).toHaveLength(2); // coder and the built-in builder
    expect(notes.every((n) => n.classList.contains('state') && !n.classList.contains('state-changed'))).toBe(true);
  });
  it("keeps the edit open with the server's reason when it refuses", async () => {
    await show();
    const section = await card('Member types');
    handlers[`PUT ${TYPES_URL}`] = () => [409, { error: 'The type scout: the model must be a Claude model of Models for tasks.' }];
    await fireEvent.click(button(section, 'Edit the type scout'));
    await fireEvent.click(button(section, 'Save type'));
    await within(section).findByText('The type scout: the model must be a Claude model of Models for tasks.');
    expect(within(section).getByRole('form', { name: 'Edit the type scout' })).toBeTruthy();
  });
  it('renames a type: the old name goes, the type keeps what it had', async () => {
    await show();
    const section = await card('Member types');
    await fireEvent.click(button(section, 'Edit the type scout'));
    const form = within(section).getByRole('form', { name: 'Edit the type scout' });
    await fireEvent.input(within(form).getByLabelText('Name of the type'), { target: { value: 'web-reader' } });
    await fireEvent.click(button(form, 'Save type'));
    await within(section).findByText('The type scout is now web-reader.');
    expect((sent('PUT')[0][1] as { value: object }).value).toEqual({ 'web-reader': SCOUT.scout });
  });
  it('a type removed in another tab keeps its draft, and the save waits for "Keep my change"', async () => {
    await show();
    const section = await card('Member types');
    await fireEvent.click(button(section, 'Edit the type scout'));
    team.entries = team.entries!.map((r) => (r.key === 'worker_member_types' ? { ...r, value: {}, last_change: change({ id: 7, key: r.key, label: r.label, old: SCOUT, new: {} }) } : r));
    await fireEvent.click(within(document.body).getAllByRole('button', { name: 'Refresh' })[0]);
    const form = await within(section).findByRole('form', { name: 'Edit the type scout' });
    await within(form).findByText(/changed after you began this edit/);
    expect(button(form, 'Save type').hasAttribute('disabled')).toBe(true);
    await fireEvent.click(button(form, 'Keep my change'));
    await fireEvent.click(button(form, 'Save type'));
    await within(section).findByText('The type scout is saved.');
    expect(sent('PUT')[0][1]).toEqual({ value: SCOUT, confirm: false, expected: 7 });
    await waitFor(() => expect(button(section, 'New type').hasAttribute('disabled')).toBe(false));
  });
  it('a built-in type is marked, keeps its name, and an edit saves only the change over it', async () => {
    await show();
    const section = await card('Member types');
    const row = within(section).getByText('Finds and reads sources on the web.').closest('li') as HTMLElement;
    expect(within(row).getByText('Built in')).toBeTruthy();
    await fireEvent.click(button(section, 'Edit the type researcher'));
    const form = within(section).getByRole('form', { name: 'Edit the type researcher' });
    expect(within(form).queryByLabelText('Name of the type')).toBeNull();
    expect(within(form).queryByLabelText('List tasks and their results')).toBeNull(); // not a member's tool
    await fireEvent.click(within(form).getByLabelText('Read a web page'));
    await fireEvent.click(button(form, 'Save type'));
    await within(section).findByText('The type researcher is saved.');
    expect((sent('PUT')[0][1] as { value: object }).value).toEqual({ ...SCOUT, researcher: { about: BUILTIN_TYPES.researcher!.about, tools: ['web_search'] } });
    expect(await within(section).findByText('Built in, changed')).toBeTruthy();
    await fireEvent.click(button(section, 'Back to built-in: researcher'));
    await within(section).findByText('The type researcher is as built in again.');
    expect((sent('PUT')[1][1] as { value: object }).value).toEqual(SCOUT);
  });
  it('a built-in saved as it comes is no change, so a later version can still update it', async () => {
    await show();
    const section = await card('Member types');
    await fireEvent.click(button(section, 'Edit the type builder'));
    await fireEvent.click(button(section, 'Save type'));
    await within(section).findByText('The type builder is saved.');
    expect((sent('PUT')[0][1] as { value: object }).value).toEqual(SCOUT);
  });
  it('hiding a built-in type saves null, and it can be shown again', async () => {
    await show();
    const section = await card('Member types');
    await fireEvent.click(button(section, 'Edit the type builder'));
    await fireEvent.click(button(section, 'Hide this type'));
    await within(section).findByText('The type builder is hidden.');
    expect((sent('PUT')[0][1] as { value: object }).value).toEqual({ ...SCOUT, builder: null });
    expect(await within(section).findByText(/Built in, hidden/)).toBeTruthy();
    await fireEvent.click(button(section, 'Show again: builder'));
    await within(section).findByText('The type builder is shown again.');
    expect((sent('PUT')[1][1] as { value: object }).value).toEqual(SCOUT);
    expect(within(section).getByText('Writes and runs code in the sandbox.')).toBeTruthy();
  });
  it('says which type may not stand now', async () => {
    await show({ skipped_types: { scout: 'The type scout: Read a web page cannot be given to a member of a team.' } });
    const section = await card('Member types');
    expect(within(section).getByText(/cannot be given to a member of a team\. A task given this type is refused until you change it\./)).toBeTruthy();
  });
  it('removes a type', async () => {
    await show();
    const section = await card('Member types');
    await fireEvent.click(button(section, 'Edit the type scout'));
    await fireEvent.click(button(section, 'Remove this type'));
    await within(section).findByText('The type scout is removed.');
    expect(sent('PUT')).toEqual([[TYPES_URL, { value: {}, confirm: false, expected: null }]]);
    await waitFor(() => expect(within(section).queryByText('Finds and reads pages on the web.')).toBeNull());
  });
});

describe('Team: roles', () => {
  it('shows the text before a skill becomes a role, and approving it is one tap', async () => {
    await show();
    const section = await card('Roles');
    expect(within(section).getByText('Not a role')).toBeTruthy();
    await fireEvent.click(button(section, 'Use as a role snow-reader'));
    const paper = await within(section).findByRole('region', { name: 'The text of snow-reader' });
    expect(paper.textContent).toContain('Read two reports.');
    expect(sent('PUT')).toEqual([]);
    await fireEvent.click(button(paper, 'Approve version 1'));
    await within(section).findByText('snow-reader is a role at version 1.');
    expect(sent('PUT')).toEqual([['/autonomy/entries/worker_personas', { value: { [READER]: 1 }, confirm: true, expected: null }]]);
    expect(within(section).getByText('A role at version 1')).toBeTruthy();
    await waitFor(() => expect(within(section).queryByRole('region')).toBeNull());
  });
  it('shows what changed and approves the version that was read', async () => {
    const changed = role({ version: 3, approved_version: 2 });
    await show({ roles: [changed], entries: [modeRow(), modelsRow(), setsRow(), rolesRow({ value: { [READER]: 2 }, source: 'owner' })] });
    handlers[`GET /autonomy/team/roles/${READER}`] = () => [200, roleText({
      version: 3, text: 'Read two reports.\nCheck the dates.', approved_version: 2, approved_text: 'Read two reports.\nCompare them.',
    })];
    const section = await card('Roles');
    expect(within(section).getByText('A role at version 2. Version 3 is not approved.')).toBeTruthy();
    await fireEvent.click(button(section, 'See what changed in snow-reader'));
    const paper = await within(section).findByRole('region');
    expect([...paper.querySelectorAll('del')].map((e) => e.textContent)).toEqual(['Compare them.']);
    expect([...paper.querySelectorAll('ins')].map((e) => e.textContent)).toEqual(['Check the dates.']);
    await fireEvent.click(button(paper, 'Approve version 3'));
    await within(section).findByText('snow-reader is a role at version 3.');
    expect(sent('PUT')).toEqual([['/autonomy/entries/worker_personas', { value: { [READER]: 3 }, confirm: true, expected: null }]]);
  });
  it('stops using one with no question, and says why one cannot be used', async () => {
    const gone = role({ id: CRITIC, name: 'snow-critic', approved_version: 1, problem: 'is not active' });
    await show({ roles: [gone, role()], entries: [modeRow(), modelsRow(), setsRow(), rolesRow({ value: { [CRITIC]: 1 }, source: 'owner' })] });
    const section = await card('Roles');
    expect(within(section).getByText('Cannot be used: this skill is not active.')).toBeTruthy();
    expect(within(section).queryByRole('button', { name: /snow-critic$/ })).toBeNull();
    await fireEvent.click(button(section, 'Stop using snow-critic as a role'));
    await within(section).findByText('snow-critic is not a role any more.');
    expect(sent('PUT')).toEqual([['/autonomy/entries/worker_personas', { value: {}, confirm: false, expected: null }]]);
  });
  const inBoth = (): TeamRow[] => [
    modeRow(), modelsRow(), setsRow(), rolesRow({ value: { [READER]: 1, [CRITIC]: 1 }, source: 'owner', last_change: change({ id: 30, key: 'worker_personas' }) }),
  ];
  it('an approval from a page read before another tab stopped a role does not bring that role back', async () => {
    await show({ roles: [role({ version: 2, approved_version: 1 }), role({ id: CRITIC, name: 'snow-critic', approved_version: 1 })], entries: inBoth() });
    const section = await card('Roles');
    let reads = 0;
    handlers[`GET /autonomy/team/roles/${READER}`] = () => {
      reads += 1;
      return [200, roleText({ version: 2, text: 'New.', approved_version: 1, approved_text: 'Old.' })];
    };
    await fireEvent.click(button(section, 'See what changed in snow-reader'));
    const paper = await within(section).findByRole('region');
    // another tab stops using snow-critic
    team.entries = team.entries!.map((r) => (r.key === 'worker_personas'
      ? { ...r, value: { [READER]: 1 }, last_change: change({ id: 31, key: r.key }) } : r));
    team.roles = team.roles!.map((r) => (r.id === CRITIC ? { ...r, approved_version: null } : r));
    await fireEvent.click(button(paper, 'Approve version 2'));
    await within(section).findByText(MOVED);
    expect(within(section).getByText('Not a role')).toBeTruthy();
    expect(within(section).getByText('The roles were changed after you opened this text.')).toBeTruthy();
    expect(button(section, 'Approve version 2').hasAttribute('disabled')).toBe(true);
    await fireEvent.click(button(section, 'Read it again'));
    await waitFor(() => expect(reads).toBe(2));
    await waitFor(() => expect(button(section, 'Approve version 2').hasAttribute('disabled')).toBe(false));
    await fireEvent.click(button(section, 'Approve version 2'));
    await within(section).findByText('snow-reader is a role at version 2.');
    expect(sent('PUT').map(([, body]) => body)).toEqual([
      { value: { [READER]: 2, [CRITIC]: 1 }, confirm: true, expected: 30 },
      { value: { [READER]: 2 }, confirm: true, expected: 31 },
    ]);
  });
  it('an approval sends the change of the roles the text was opened at, also after the page has read a newer one', async () => {
    await show({ roles: [role({ version: 2, approved_version: 1 })], entries: inBoth() });
    const section = await card('Roles');
    let wait: Promise<void> = Promise.resolve();
    handlers[`GET /autonomy/team/roles/${READER}`] = () => [200, roleText({ version: 2, text: 'New.', approved_version: 1, approved_text: 'Old.' })];
    const real = globalThis.fetch;
    vi.stubGlobal('fetch', async (url: string, init?: RequestInit) => { if (url.includes('/team/roles/')) await wait; return real(url, init); });
    let go = () => {};
    wait = new Promise((resolve) => { go = resolve; });
    await fireEvent.click(button(section, 'See what changed in snow-reader'));
    // the page reads a newer change while the text is on its way
    team.entries = team.entries!.map((r) => (r.key === 'worker_personas' ? { ...r, last_change: change({ id: 31, key: r.key }) } : r));
    team.roles = team.roles!.map((r) => ({ ...r, description: 'Read again.' }));
    await fireEvent.click(screen.getByRole('button', { name: 'Refresh' }));
    await within(section).findByText('Read again.');
    go();
    const paper = await within(section).findByRole('region');
    await within(paper).findByText('The roles were changed after you opened this text.');
    expect(button(paper, 'Approve version 2').hasAttribute('disabled')).toBe(true);
    await fireEvent.click(button(paper, 'Read it again'));
    await waitFor(() => expect(button(section, 'Approve version 2').hasAttribute('disabled')).toBe(false));
    await fireEvent.click(button(section, 'Approve version 2'));
    await within(section).findByText('snow-reader is a role at version 2.');
    expect(sent('PUT').map(([, body]) => (body as { expected: number }).expected)).toEqual([31]);
  });
  it('an ordinary approval puts no warning into the page', async () => {
    await show();
    const section = await card('Roles');
    await fireEvent.click(button(section, 'Use as a role snow-reader'));
    const paper = await within(section).findByRole('region');
    const added = boxes();
    await fireEvent.click(button(paper, 'Approve version 1'));
    await within(section).findByText('snow-reader is a role at version 1.');
    expect(await added()).toBe(0);
    expect(within(section).queryByRole('region')).toBeNull();
  });
  describe('texts that answer late', () => {
    type Wait = { id: string; answer: (status: number, body: unknown) => Promise<void> };
    let waits: Wait[];
    const old = { text: 'Earlier.' };
    beforeEach(() => {
      waits = [];
      const real = globalThis.fetch;
      vi.stubGlobal('fetch', (url: string, init?: RequestInit) => (url.includes('/team/roles/')
        ? new Promise((resolve) => waits.push({
          id: url.split('/').pop() as string,
          answer: async (status, body) => { resolve(new Response(JSON.stringify(body), { status })); await settle(); },
        }))
        : real(url, init)));
    });
    const reader = (over = {}) => roleText({ version: 1, text: 'Text of the reader.', ...over });
    const critic = (over = {}) => roleText({ id: CRITIC, name: 'snow-critic', version: 1, text: 'Text of the critic.', ...over });
    async function both() {
      await show({ roles: [role(), role({ id: CRITIC, name: 'snow-critic' })], entries: [modeRow(), modelsRow(), setsRow(), rolesRow()] });
      return card('Roles');
    }
    const use = (section: HTMLElement, name: string) => fireEvent.click(button(section, `Use as a role ${name}`));
    const failed = { error: 'The text could not be read.' };
    it.each([[200, () => reader()], [500, () => failed]] as [number, () => unknown][])('of a role that is not open any more: %i', async (status, body) => {
      const section = await both();
      await use(section, 'snow-reader');
      await use(section, 'snow-critic');
      await waits[1].answer(200, critic());
      const paper = within(section).getByRole('region', { name: 'The text of snow-critic' });
      expect(document.activeElement).toBe(paper);
      await waits[0].answer(status, body());
      expect(waits.map((w) => w.id)).toEqual([READER, CRITIC]);
      expect(within(section).getByRole('region')).toBe(paper);
      expect(paper.textContent).toContain('Text of the critic.');
      expect(document.activeElement).toBe(paper);
      expect(button(paper, 'Approve version 1').hasAttribute('disabled')).toBe(false);
      expect(within(section).queryByRole('alert')).toBeNull();
      await fireEvent.click(button(paper, 'Approve version 1'));
      await within(section).findByText('snow-critic is a role at version 1.');
      expect(sent('PUT').map(([, b]) => (b as { value: Roles }).value)).toEqual([{ [CRITIC]: 1 }]);
    });
    it('of a role that was closed say nothing', async () => {
      const section = await both();
      await use(section, 'snow-reader');
      await use(section, 'snow-reader'); // closes it
      await waits[0].answer(500, failed);
      expect(within(section).queryByRole('alert')).toBeNull();
    });
    it('do not bring back an earlier text of another role', async () => {
      const section = await both();
      await use(section, 'snow-critic');
      await waits[0].answer(200, critic(old));
      await fireEvent.click(button(section, 'Use as a role snow-critic')); // closes it
      await use(section, 'snow-reader');
      await use(section, 'snow-critic');
      await waits[1].answer(200, reader());
      expect(within(section).queryByRole('region')).toBeNull();
      expect(section.textContent).not.toContain('Earlier.');
      await waits[2].answer(200, critic());
      expect(within(section).getByRole('region').textContent).toContain('Text of the critic.');
    });
    it.each([[200, () => reader(old)], [500, () => failed]] as [number, () => unknown][])('of a role that was closed and opened again: the later read wins, the earlier answers first with %i', async (status, body) => {
      const section = await both();
      await use(section, 'snow-reader');
      await use(section, 'snow-reader'); // closes it
      await use(section, 'snow-reader');
      expect(waits.length).toBe(2);
      await waits[0].answer(status, body());
      expect(within(section).queryByRole('region')).toBeNull();
      expect(within(section).queryByRole('alert')).toBeNull();
      await waits[1].answer(200, reader());
      const paper = within(section).getByRole('region');
      expect(paper.textContent).toContain('Text of the reader.');
      expect(document.activeElement).toBe(paper);
    });
    it.each([[200, () => reader(old)], [500, () => failed]] as [number, () => unknown][])('of a role that was closed and opened again: the later read wins, the earlier answers last with %i', async (status, body) => {
      const section = await both();
      await use(section, 'snow-reader');
      await use(section, 'snow-reader'); // closes it
      await use(section, 'snow-reader');
      await waits[1].answer(200, reader());
      const paper = within(section).getByRole('region');
      (button(paper, 'Approve version 1') as HTMLButtonElement).focus();
      await waits[0].answer(status, body());
      expect(within(section).getByRole('region').textContent).toContain('Text of the reader.');
      expect(document.activeElement).toBe(button(paper, 'Approve version 1'));
      expect(within(section).queryByRole('alert')).toBeNull();
    });
    it('say nothing of a newer change when they come during a save elsewhere', async () => {
      await show({ roles: [role({ version: 2, approved_version: 1 })], entries: inBoth() });
      const section = await card('Roles');
      await fireEvent.click(button(section, 'See what changed in snow-reader'));
      const real = globalThis.fetch;
      let finish = () => {};
      vi.stubGlobal('fetch', (url: string, init?: RequestInit) => (init?.method === 'PUT'
        ? new Promise((resolve) => { finish = () => resolve(real(url, init)); })
        : real(url, init)));
      await fireEvent.click(document.getElementById('team-mode-on') as HTMLElement);
      await waits[0].answer(200, roleText({ version: 2, text: 'New.', approved_version: 1, approved_text: 'Old.' }));
      expect(within(section).getByRole('region').textContent).toContain('New.');
      expect(within(section).queryByText('The roles were changed after you opened this text.')).toBeNull();
      finish();
      await screen.findByText('On. New tasks may be given a role, a model and a tool list.');
      await settle();
      expect(within(section).queryByText('The roles were changed after you opened this text.')).toBeNull();
      expect(button(section, 'Approve version 2').hasAttribute('disabled')).toBe(false);
    });
    it('of "Read it again": the later read wins', async () => {
      await show({ roles: [role({ version: 2, approved_version: 1 })], entries: inBoth() });
      const section = await card('Roles');
      const text = (words: string) => roleText({ version: 2, text: words, approved_version: 1, approved_text: 'Old.' });
      await fireEvent.click(button(section, 'See what changed in snow-reader'));
      await waits[0].answer(200, text('First.'));
      const move = async (id: number) => {
        team.entries = team.entries!.map((r) => (r.key === 'worker_personas' ? { ...r, last_change: change({ id, key: r.key }) } : r));
        await fireEvent.click(screen.getByRole('button', { name: 'Refresh' }));
        await settle();
      };
      await move(31);
      await fireEvent.click(button(section, 'Read it again'));
      await move(32);
      await fireEvent.click(button(section, 'Read it again'));
      await waits[2].answer(200, text('Third.'));
      expect(section.textContent).toContain('Third.');
      expect(button(section, 'Approve version 2').hasAttribute('disabled')).toBe(false);
      await waits[1].answer(200, text('Second.'));
      expect(section.textContent).toContain('Third.');
      expect(section.textContent).not.toContain('Second.');
      await fireEvent.click(button(section, 'Approve version 2'));
      await within(section).findByText('snow-reader is a role at version 2.');
      expect(sent('PUT').map(([, b]) => (b as { expected: number }).expected)).toEqual([32]);
    });
  });
  it('a stop the server asks about shows the question under the role, and cancel returns to its button', async () => {
    await show({ roles: [role({ id: CRITIC, name: 'snow-critic', approved_version: 1, problem: 'is not active' }), role({ approved_version: 1 })], entries: inBoth() });
    const section = await card('Roles');
    let body: unknown = null;
    handlers['PUT /autonomy/entries/worker_personas'] = (b) => {
      body = b;
      return (b as { confirm: boolean }).confirm ? [200, { enabled: true, changed: true, entry: team.entries![3] }] : [409, { error: ASK, needs_confirm: true }];
    };
    for (const name of ['snow-reader', 'snow-critic']) {
      const stop = button(section, `Stop using ${name} as a role`);
      await fireEvent.click(stop);
      const question = await within(section).findByRole('group', { name: ASK });
      expect(question.closest('li')).toBe(stop.closest('li'));
      await waitFor(() => expect(document.activeElement).toBe(question));
      await fireEvent.click(button(question, 'Cancel'));
      await waitFor(() => expect(stop.closest('li')!.contains(document.activeElement)).toBe(true));
    }
    await fireEvent.click(button(section, 'Stop using snow-reader as a role'));
    await fireEvent.click(await within(section).findByRole('button', { name: 'Stop using' }));
    await within(section).findByText('snow-reader is not a role any more.');
    expect(body).toEqual({ value: { [CRITIC]: 1 }, confirm: true, expected: 30 });
  });
  it('the text read decides what is shown: one changed since the list was read is shown as a change', async () => {
    await show({ roles: [role({ approved_version: 1 })], entries: [modeRow(), modelsRow(), setsRow(), rolesRow({ value: { [READER]: 1 }, source: 'owner' })] });
    const section = await card('Roles');
    handlers[`GET /autonomy/team/roles/${READER}`] = () => [200, roleText({ version: 2, text: 'New.', approved_version: 1, approved_text: 'Old.' })];
    await fireEvent.click(button(section, 'Read snow-reader'));
    const paper = await within(section).findByRole('region');
    expect([...paper.querySelectorAll('del')].map((e) => e.textContent)).toEqual(['Old.']);
    expect(paper.textContent).not.toContain('A task given this role gets this text');
    expect(button(paper, 'Approve version 2')).toBeTruthy();
  });
  it('the text of a role is the approved one, with nothing to approve', async () => {
    await show({ roles: [role({ approved_version: 1 })], entries: [modeRow(), modelsRow(), setsRow(), rolesRow({ value: { [READER]: 1 }, source: 'owner' })] });
    const section = await card('Roles');
    handlers[`GET /autonomy/team/roles/${READER}`] = () => [200, roleText({ text: 'Now.', approved_version: 1, approved_text: 'Approved.' })];
    await fireEvent.click(button(section, 'Read snow-reader'));
    const paper = await within(section).findByRole('region');
    expect(paper.textContent).toContain('Approved.');
    expect(paper.textContent).not.toContain('Now.');
    expect(within(paper).queryByRole('button')).toBeNull();
  });
  it('says what failed when a text cannot be read', async () => {
    await show();
    const section = await card('Roles');
    handlers[`GET /autonomy/team/roles/${READER}`] = () => [404, { error: 'There is no such skill.' }];
    await fireEvent.click(button(section, 'Use as a role snow-reader'));
    await within(section).findByText('There is no such skill.');
    expect(within(section).queryByRole('region')).toBeNull();
  });
  it('is searched when there are many', async () => {
    const many = Array.from({ length: 12 }, (_, n) => role({ id: `id-${n}`, name: `skill-${n}`, description: '' }));
    await show({ roles: many });
    const section = await card('Roles');
    await fireEvent.input(within(section).getByLabelText('Search skills'), { target: { value: 'skill-11' } });
    expect(within(section).getAllByRole('listitem').length).toBe(1);
    await fireEvent.input(within(section).getByLabelText('Search skills'), { target: { value: 'none' } });
    expect(within(section).getByText('No skill matches.')).toBeTruthy();
  });
});

describe('Team: what cannot be shown', () => {
  it.each([
    [[200, { enabled: false }], /Autonomy settings are off/],
    [[200, { enabled: true, loaded: false, message: 'The saved settings could not be read.' }], /could not be read/],
    [[403, { error: 'forbidden' }], /Sign in through the login page/],
    [[404, { error: 'x' }], /not available on this server/],
    [[500, { error: 'The request could not be processed.' }], /Could not load the settings/],
  ] as [Answer, RegExp][])('%j', async (reply, words) => {
    handlers['GET /autonomy/team'] = () => reply;
    render(Limits);
    expect((await screen.findAllByText(words)).length).toBeGreaterThan(0);
    expect(screen.queryByRole('heading', { name: 'Tool sets' })).toBeNull();
  });
});

describe('the words', () => {
  it('the models in use are the list or the server\'s two', () => {
    expect(modelsInUse(modelsRow(), MODELS)).toEqual(['claude-sonnet-5-5', 'claude-opus-5-5']);
    expect(modelsInUse(modelsRow({ value: ['claude-haiku-5-5'] }), MODELS)).toEqual(['claude-haiku-5-5']);
  });
  it('a clash names both sides', () => {
    expect(clashText(['recall_deep', 'write_file'], TOOLS)).toBeNull();
    expect(clashText(['web_search', 'write_file'], TOOLS)).toBeNull();
    expect(clashText(['web_search', 'recall_deep'], TOOLS)).toContain('Read memory');
  });
  it('a set\'s name', () => {
    expect(setNameProblem('a-b_2', {})).toBeNull();
    for (const bad of ['', 'A', '2a', 'a b', 'a'.repeat(32)]) expect(setNameProblem(bad, {})).not.toBeNull();
    expect(setNameProblem('constructor', {})).toBeNull();
  });
  it('a role\'s state, the roles first', () => {
    expect(roleWords(role({ approved_version: 1 }))).toBe('A role at version 1');
    const names = rolesSorted([role({ name: 'a' }), role({ name: 'z', approved_version: 1 })]).map((r) => r.name);
    expect(names).toEqual(['z', 'a']);
  });
  it('the lines that changed', () => {
    expect(diffLines('a\nb\nc', 'a\nc\nd').map((l) => `${l.kind[0]}${l.text}`)).toEqual(['sa', 'rb', 'sc', 'ad']);
    expect(diffLines('', 'a').map((l) => l.kind)).toEqual(['removed', 'added']);
  });
  it('a change, in the list', () => {
    const at = { label: 'Tool sets', key: 'worker_tool_sets' };
    expect(teamChangeLine(change({ ...at, old: { a: ['x'], b: ['y'] }, new: { a: ['z'], c: ['y'] } }), [])).toMatch(/^Tool sets: c added, b removed, and a changed, from the dashboard,/);
    expect(teamChangeLine(change({ ...at, old: { a: ['x'] }, new: { a: ['x'], constructor: ['y'] } }), [])).toMatch(/^Tool sets: constructor added,/);
    expect(teamChangeLine(change({ ...at, old: null, new: { a: ['z'] } }), [])).toMatch(/^Tool sets: the starting sets to 1 set,/);
    expect(teamChangeLine(change({ key: 'worker_personas', label: 'Roles', old: {}, new: { [READER]: 1 } }), [role()])).toMatch(/^Roles: snow-reader added,/);
    expect(teamChangeLine(change({ key: 'worker_member_types', label: 'Member types', old: SCOUT, new: {} }), [])).toMatch(/^Member types: scout removed,/);
    expect(teamChangeLine(change({ key: 'worker_member_types', label: 'Member types', old: null, new: SCOUT }), [])).toMatch(/^Member types: the built-in types to 1 change,/);
    const types = { key: 'worker_member_types', label: 'Member types' };
    expect(teamChangeLine(change({ ...types, old: { builder: null, researcher: SCOUT.scout }, new: { scout: SCOUT.scout } }), [], BUILTIN_TYPES))
      .toMatch(/^Member types: scout added, builder shown again, and researcher back to built-in,/);
    expect(teamChangeLine(change({ ...types, old: {}, new: { builder: null } }), [], BUILTIN_TYPES)).toMatch(/^Member types: builder hidden,/);
    expect(teamChangeLine(change({ key: 'worker_options_mode', label: 'Mode', old: null, new: 'on' }), [])).toMatch(/^Mode: Off to On,/);
    expect(teamChangeLine(change({ key: 'worker_models', label: 'Models', old: ['a'], new: null }), [])).toMatch(/^Models: a to the server's two,/);
  });
});

describe('goals with a team', () => {
  const puts = () => calls.filter((c) => c.method === 'PUT');
  const entries = (...rows: TeamRow[]) => {
    team.entries = [modeRow({ value: 'on' }), modelsRow(), setsRow(), rolesRow(), ...rows];
  };
  async function show() {
    render(Limits);
    return within((await screen.findByRole('heading', { name: 'Goals with a team' })).closest('section') as HTMLElement);
  }

  it('asks before a team is turned on, and Cancel sends nothing more', async () => {
    const card = await show();
    const on = card.getByRole('radio', { name: 'On' });
    expect((card.getByRole('radio', { name: 'Off' }) as HTMLInputElement).checked).toBe(true);
    await fireEvent.click(on);
    expect(await card.findByText(TEAM_ASK)).toBeTruthy();
    await fireEvent.click(card.getByRole('button', { name: 'Cancel' }));
    await waitFor(() => expect((card.getByRole('radio', { name: 'Off' }) as HTMLInputElement).checked).toBe(true));
    expect(puts()).toEqual([{ method: 'PUT', url: '/autonomy/entries/coordinator_mode', body: { value: 'on', confirm: false, expected: null } }]);
  });

  it('turns it on once confirmed', async () => {
    const card = await show();
    await fireEvent.click(card.getByRole('radio', { name: 'On' }));
    await fireEvent.click(await card.findByRole('button', { name: 'Turn on' }));
    expect(await card.findByText('On. A new goal may be made with a team.')).toBeTruthy();
    expect(puts()[1].body).toEqual({ value: 'on', confirm: true, expected: null });
    expect((card.getByRole('radio', { name: 'On' }) as HTMLInputElement).checked).toBe(true);
  });

  it.each([
    ['team_formation_mode', 'Let Nous form a team for a goal', 'Authorize automatic formation?'],
    ['goal_resource_mode', 'Let goals use configured resources', 'Authorize standing access?'],
    ['goal_auto_finish_mode', "Finish a team's goal when a check confirms it is done", 'Authorize finishing without you?'],
    ['team_online_shared_mode', 'Let online members share a folder', 'Authorize a shared folder?'],
    ['team_repositories_mode', 'Let teams make repositories', 'Authorize repositories?'],
  ])('confirms enabling %s and can turn it off again', async (key, label, confirmation) => {
    entries(coordinatorRow({value: 'on'}), coordinatorRow({key, label}));
    await show();
    const panel = within(screen.getByRole('region', {name: label}));
    await fireEvent.click(panel.getByRole('radio', {name: 'On'}));
    expect(await panel.findByText(confirmation)).toBeTruthy();
    await waitFor(() => expect((panel.getByRole('radio', {name: 'Off'}) as HTMLInputElement).checked).toBe(true));
    await fireEvent.click(panel.getByRole('button', {name: 'Turn on'}));
    await waitFor(() => expect((panel.getByRole('radio', {name: 'On'}) as HTMLInputElement).checked).toBe(true));
    expect(puts()[1]).toMatchObject({url: `/autonomy/entries/${key}`, body: {value: 'on', confirm: true}});
    await fireEvent.click(panel.getByRole('radio', {name: 'Off'}));
    await waitFor(() => expect(puts()[2]).toMatchObject({url: `/autonomy/entries/${key}`, body: {value: 'off', confirm: false, expected: 41}}));
  });

  it('adds a connected tool that only reads once confirmed, and removes one without asking', async () => {
    entries(coordinatorRow({ value: 'on' }), readOnlyRow());
    await show();
    const panel = within(screen.getByRole('region', { name: 'Connected tools that only read' }));
    expect(panel.getByText('None. A waiting plan step holds every call of a connected service.')).toBeTruthy();
    expect((panel.getByRole('button', { name: 'Add' }) as HTMLButtonElement).disabled).toBe(true);
    await fireEvent.input(panel.getByLabelText('Add a tool'), { target: { value: ' mcp__docs__search ' } });
    await fireEvent.click(panel.getByRole('button', { name: 'Add' }));
    const question = await panel.findByRole('group', { name: 'Calls of it then go ahead while a plan step waits.' });
    await fireEvent.click(within(question).getByRole('button', { name: 'Add' }));
    expect(await panel.findByText('mcp__docs__search added.')).toBeTruthy();
    expect(panel.getByText('mcp__docs__search')).toBeTruthy();
    expect((panel.getByLabelText('Add a tool') as HTMLInputElement).value).toBe('');
    expect(puts().map((c) => c.body)).toEqual([
      { value: ['mcp__docs__search'], confirm: false, expected: null },
      { value: ['mcp__docs__search'], confirm: true, expected: null },
    ]);
    await fireEvent.click(panel.getByRole('button', { name: 'Remove mcp__docs__search' }));
    expect(await panel.findByText('mcp__docs__search removed.')).toBeTruthy();
    expect(puts()[2]).toMatchObject({ url: '/autonomy/entries/team_read_only_tools', body: { value: [], confirm: false, expected: 41 } });
  });

  it.each([
    ['team_private_skills', 'Skills members may not read', 'Add a skill', 'Snow reader', 'None. Members may read any skill Nous offers them.', false],
    ['team_public_facts', 'Your public facts', 'Add a fact', 'jane@work.example', 'None. The check judges every name, address and handle in a brief.', true],
    ['team_shareable_folders', 'Folders online members may read', 'Add a folder', 'sites', "None. No folder of the workspace is open to members that can go online.", true],
    ['team_closed_folders', 'Folders online members may never read', 'Add a folder', 'email-drafts', 'Only the built-in folders are closed.', false],
  ])('edits %s with the read-only list\'s editor, and asks only for the change that opens something', async (key, label, add, name, none, addAsks) => {
    entries(coordinatorRow({ value: 'on' }), listRow(key, label));
    await show();
    const panel = within(screen.getByRole('region', { name: label }));
    expect(panel.getByText(none)).toBeTruthy();
    await fireEvent.input(panel.getByLabelText(add), { target: { value: ` ${name} ` } });
    await fireEvent.click(panel.getByRole('button', { name: 'Add' }));
    if (addAsks) {
      const question = await panel.findByRole('group', { name: `That opens ${key}.` });
      await fireEvent.click(within(question).getByRole('button', { name: 'Add' }));
    }
    expect(await panel.findByText(`${name} added.`)).toBeTruthy();
    expect((panel.getByLabelText(add) as HTMLInputElement).value).toBe('');
    await fireEvent.click(panel.getByRole('button', { name: `Remove ${name}` }));
    if (!addAsks) {
      const question = await panel.findByRole('group', { name: `That opens ${key}.` });
      await fireEvent.click(within(question).getByRole('button', { name: 'Remove' }));
    }
    expect(await panel.findByText(`${name} removed.`)).toBeTruthy();
    expect(puts().map((c) => [c.url, c.body])).toEqual([
      [`/autonomy/entries/${key}`, { value: [name], confirm: false, expected: null }],
      ...(addAsks ? [[`/autonomy/entries/${key}`, { value: [name], confirm: true, expected: null }]] : []),
      [`/autonomy/entries/${key}`, { value: [], confirm: false, expected: 41 }],
      ...(addAsks ? [] : [[`/autonomy/entries/${key}`, { value: [], confirm: true, expected: 41 }]]),
    ]);
    expect(teamChangeLine(change({ id: 1, key, label: 'L', old: null, new: [name, 'more'] }), [])).toMatch(new RegExp(`^L: none to ${name} and more, `));
  });

  it('says under the folder lists that * opens every folder but the closed ones, and which folders are always closed', async () => {
    entries(coordinatorRow({ value: 'on' }), listRow('team_shareable_folders', 'Folders online members may read'), listRow('team_closed_folders', 'Folders online members may never read'));
    await show();
    const open = within(screen.getByRole('region', { name: 'Folders online members may read' }));
    expect(open.getByText(/\* opens every folder except the closed ones\.$/)).toBeTruthy();
    const closed = within(screen.getByRole('region', { name: 'Folders online members may never read' }));
    expect(closed.getByText(/Always closed: intentions, goals, attachments, claude-jobs, \.nous-undo, secrets, health, health-data, identity, skills\.$/)).toBeTruthy();
    expect(closed.getByLabelText('Add a folder').getAttribute('aria-describedby')).toBe('team-closed-folders-hint');
  });

  it('says a change of the read-only list and of the shared folder in words', () => {
    expect(teamChangeLine(change({ id: 1, key: 'team_read_only_tools', label: 'L', old: null, new: ['mcp__a__b', 'mcp__c__d'] }), []))
      .toMatch(/^L: none to mcp__a__b and mcp__c__d, /);
    expect(teamChangeLine(change({ id: 1, key: 'team_online_shared_mode', label: 'L', old: 'off', new: 'on' }), [])).toMatch(/^L: Off to On, /);
  });

  it('lists who uses the tools a goal is allowed, and that the web is another member\'s', async () => {
    const card = await show();
    const list = card.getByRole('heading', { name: TOOL_USE_TITLE }).parentElement as HTMLElement;
    expect([...list.querySelectorAll('dl > div')].map((d) => [d.querySelector('dt')!.textContent, d.querySelector('dd')!.textContent])).toEqual([
      ['Tools of a connected service', 'a member'], ['Use a website in a browser', 'a member'], ['Send email', 'the coordinator'],
    ]);
    expect(within(list).getByText(TEAM_TOOLS_NOTE)).toBeTruthy();
    cleanup();
    team.tool_use = undefined; // a server that does not say it yet
    expect((await show()).queryByRole('heading', { name: TOOL_USE_TITLE })).toBeNull();
  });

  it('says when the roles and tool lists it needs are off', async () => {
    entries(coordinatorRow({ value: 'on' }), checkRow(), checkModelRow());
    team.entries![0] = modeRow({ value: 'off' });
    const card = await show();
    expect(card.getByText(/A team also needs/)).toBeTruthy();
    cleanup();
    team.entries![0] = modeRow({ value: 'on' });
    expect((await show()).queryByText(/A team also needs/)).toBeNull();
  });

  it('offers the three answers in words and starts at the first', async () => {
    const card = await show();
    const group = within(card.getByRole('group', { name: 'Before a member that can go online gets its task' }));
    expect(group.getAllByRole('radio').map((r) => (r as HTMLInputElement).value)).toEqual(['refuse', 'check', 'skip']);
    expect((group.getByRole('radio', { name: 'Do not start it' }) as HTMLInputElement).checked).toBe(true);
    expect(card.getByText(/Try the check on 40 made-up briefs/)).toBeTruthy();
  });

  it('takes the check without a question and asks before starting without one', async () => {
    const card = await show();
    await fireEvent.click(card.getByRole('radio', { name: 'Check its brief' }));
    expect(await card.findByText('Check its brief.')).toBeTruthy();
    await fireEvent.click(card.getByRole('radio', { name: 'Start it without a check' }));
    expect(await card.findByText(SKIP_ASK)).toBeTruthy();
    await fireEvent.click(card.getByRole('button', { name: 'Start it without a check' }));
    await waitFor(() => expect(puts()).toHaveLength(3));
    expect(puts().map((c) => (c.body as { value: string; confirm: boolean }))).toEqual([
      { value: 'check', confirm: false, expected: null },
      { value: 'skip', confirm: false, expected: 41 },
      { value: 'skip', confirm: true, expected: 41 },
    ]);
  });

  it('puts the answer back when a change is refused', async () => {
    handlers['PUT /autonomy/entries/brief_check_mode'] = () => [409, { error: MOVED }];
    const card = await show();
    await fireEvent.click(card.getByRole('radio', { name: 'Check its brief' }));
    expect(await card.findByRole('alert')).toBeTruthy();
    expect((card.getByRole('radio', { name: 'Do not start it' }) as HTMLInputElement).checked).toBe(true);
  });

  it('saves the model, keeps one that is not offered any more in the list, and puts it back when refused', async () => {
    entries(coordinatorRow(), checkRow(), checkModelRow({ value: 'claude-old' }));
    const card = await show();
    const select = card.getByLabelText('Model of the check') as HTMLSelectElement;
    expect([...select.options].map((o) => o.value)).toEqual(['claude-sonnet-5-5', 'claude-opus-5-5', 'claude-haiku-5-5', 'claude-old']);
    handlers['PUT /autonomy/entries/brief_check_model'] = () => [409, { error: MOVED }];
    await fireEvent.change(select, { target: { value: 'claude-opus-5-5' } });
    expect(await card.findByRole('alert')).toBeTruthy();
    expect(select.value).toBe('claude-old');
    handlers['PUT /autonomy/entries/brief_check_model'] = save('brief_check_model');
    await fireEvent.change(select, { target: { value: 'claude-opus-5-5' } });
    await waitFor(() => expect(puts()[1].body).toEqual({ value: 'claude-opus-5-5', confirm: false, expected: null }));
  });

  it('shows what the check did today', async () => {
    team.checks = { clean: 4, found: 2, unavailable: 1, requests: 9, not_started: 1 };
    const card = await show();
    expect(card.getByText('Today (UTC): 7 checks, 4 clean, 2 with something found, 1 without an answer. 1 task not started.')).toBeTruthy();
  });

  it('is not shown by a server that does not know it', async () => {
    team.entries = [modeRow(), modelsRow(), setsRow(), rolesRow()];
    render(Limits);
    await screen.findByRole('heading', { name: 'Roles' });
    expect(screen.queryByRole('heading', { name: 'Goals with a team' })).toBeNull();
  });

  it('words', () => {
    expect(checksText(undefined)).toBeNull();
    expect(checksText({ clean: 0, found: 0, unavailable: 0, requests: 0, not_started: 0 })).toBe('No check today (UTC).');
    const line = (key: string, old: unknown, now: unknown) => teamChangeLine(change({ id: 1, key, label: 'L', old, new: now }), []);
    expect(line('coordinator_mode', null, 'on')).toContain('L: Off to On');
    expect(line('brief_check_mode', null, 'check')).toContain('L: Do not start it to Check its brief');
    expect(line('brief_check_model', null, 'claude-opus-5-5')).toContain('L: claude-haiku-5-5 to claude-opus-5-5');
  });
});

describe('Team: the review of a team\'s work', () => {
  const OFF_ASK = 'A team\'s file or report may then be sent without a reviewer passing it first.';
  const entries = (over: Partial<TeamRow> = {}) => [modeRow(), modelsRow(), setsRow(), rolesRow(), reviewRow(over), reviewModelRow()];
  const DORMANT = { enabled: true, mode: 'dormant', requested_at: null, pending_restart: false, activated_at: null };
  const statusLine = () => document.getElementById('team-review-status')?.textContent;
  beforeEach(() => {
    handlers['GET /goals/reviews/status'] = () => [200, DORMANT];
    handlers['PUT /autonomy/entries/goal_review_model'] = save('goal_review_model');
    handlers['PUT /autonomy/entries/goal_review_enabled'] = (body) => {
      const { value, confirm } = body as { value: boolean; confirm: boolean };
      if (value === false && !confirm) return [409, { error: OFF_ASK, needs_confirm: true }];
      return save('goal_review_enabled')(body);
    };
  });

  it('is on by default with its words; turning it off asks first, and sends a boolean', async () => {
    await show({ entries: entries() });
    const section = await card("Review a team's work before it is sent");
    expect((document.getElementById('team-review-true') as HTMLInputElement).checked).toBe(true);
    expect(within(section).getByText('On')).toBeTruthy();
    await fireEvent.click(document.getElementById('team-review-false') as HTMLElement);
    expect(await within(section).findByText(OFF_ASK)).toBeTruthy();
    await waitFor(() => expect((document.getElementById('team-review-true') as HTMLInputElement).checked).toBe(true));
    await fireEvent.click(button(section, 'Turn off'));
    await waitFor(() => expect(sent('PUT').at(-1)).toEqual(
      ['/autonomy/entries/goal_review_enabled', { value: false, confirm: true, expected: null }]));
    await waitFor(() => expect((document.getElementById('team-review-false') as HTMLInputElement).checked).toBe(true));
  });

  it('the model is picked from automatic and the owner\'s Claude models, applied in one act', async () => {
    await show({ entries: entries() });
    const section = await card("Review a team's work before it is sent");
    const select = within(section).getByLabelText('Model of the review') as HTMLSelectElement;
    expect([...select.options].map((o) => [o.value, o.textContent])).toEqual([['auto', 'Automatic'], ['claude-opus-5-5', 'claude-opus-5-5']]);
    await fireEvent.change(select, { target: { value: 'claude-opus-5-5' } });
    await waitFor(() => expect(sent('PUT').at(-1)).toEqual(
      ['/autonomy/entries/goal_review_model', { value: 'claude-opus-5-5', confirm: false, expected: null }]));
  });

  it('Activate review says the policy in force and the restart, asks, then sends the request once', async () => {
    const requested = { ...DORMANT, requested_at: '2026-12-16T10:00:00+00:00', pending_restart: true };
    handlers['POST /goals/reviews/activate'] = () => {
      handlers['GET /goals/reviews/status'] = () => [200, requested];
      return [202, { requested_at: requested.requested_at, pending_restart: true }];
    };
    await show({ entries: entries({ value: false }) });
    const section = await card("Review a team's work before it is sent");
    await waitFor(() => expect(statusLine()).toBe('Review is not active yet. Teams work as they do now.'));
    expect(within(section).getByText(/Review is off now/)).toBeTruthy();
    expect(within(section).getByText(/after the next restart of Nous, not now/)).toBeTruthy();
    await fireEvent.click(button(section, 'Activate review'));
    await within(section).findByText(/Review is off now/, { selector: '#team-sentence' });
    const asked = document.getElementById('team-ask') as HTMLElement;
    expect(asked.textContent).toContain('Review is off now');
    expect(sent('POST')).toEqual([]);
    await fireEvent.click(within(asked).getByRole('button', { name: 'Request it' }));
    const said = await within(section).findByRole('status');
    expect(said.textContent).toBe('Your request is kept.');
    await waitFor(() => expect(statusLine()).toContain('Review starts after the next restart of Nous'));
    expect(within(section).queryByRole('button', { name: 'Activate review' })).toBeNull();
    expect(sent('POST')).toEqual([['/goals/reviews/activate', {}]]);
  });

  it.each([
    [{ enabled: true, mode: 'ready', requested_at: '2026-12-16T10:00:00+00:00', pending_restart: false, activated_at: '2026-12-16T11:00:00+00:00' }, /^Review is active since /],
    [{ enabled: true, mode: 'blocked', requested_at: '2026-12-16T10:00:00+00:00', pending_restart: false, activated_at: null }, /^Review is blocked: .*team work is held/],
    [{ enabled: true, mode: 'dormant', requested_at: '2026-12-16T10:00:00+00:00', pending_restart: true, activated_at: null }, /^Requested .*after the next restart of Nous/],
    [{ enabled: false }, /^Goals are off/],
  ])('says where review stands and offers no request once asked, active or blocked (%#)', async (status, words) => {
    handlers['GET /goals/reviews/status'] = () => [200, status];
    await show({ entries: entries() });
    const section = await card("Review a team's work before it is sent");
    await waitFor(() => expect(statusLine()).toMatch(words));
    expect(within(section).queryByRole('button', { name: 'Activate review' })).toBeNull();
  });

  it('a blocked gate says the server\'s reason as text', async () => {
    const problem = '<b>coverage</b> did not pass for 2 goals';
    handlers['GET /goals/reviews/status'] = () => [200, { enabled: true, mode: 'blocked', requested_at: null, pending_restart: false, activated_at: '2026-12-16T11:00:00+00:00', problem }];
    await show({ entries: entries() });
    await card("Review a team's work before it is sent");
    await waitFor(() => expect(document.getElementById('team-review-problem')?.textContent).toBe(`Why it is blocked: ${problem}`));
    expect(document.querySelector('#team-review-problem b')).toBeNull();
  });

  it('a status that cannot be read is said under the review, and the rest of the card stays', async () => {
    handlers['GET /goals/reviews/status'] = () => [500, { error: 'down' }];
    await show({ entries: entries() });
    const section = await card("Review a team's work before it is sent");
    await waitFor(() => expect(statusLine()).toBe('Could not read whether review is active. Refresh to try again.'));
    expect(within(section).getByLabelText('Model of the review')).toBeTruthy();
    expect(within(section).queryByRole('button', { name: 'Activate review' })).toBeNull();
  });

  it('a refused request says the server\'s sentence', async () => {
    handlers['POST /goals/reviews/activate'] = () => [503, { error: 'Review is not available on this server now.', code: 'not_available' }];
    await show({ entries: entries() });
    const section = await card("Review a team's work before it is sent");
    expect(within(section).getByText(/Review is on now/)).toBeTruthy();
    await fireEvent.click(button(section, 'Activate review'));
    await fireEvent.click(await within(section).findByRole('button', { name: 'Request it' }));
    expect((await within(section).findByRole('alert')).textContent).toBe('Review is not available on this server now.');
  });

  it('a change of either is said in words', () => {
    const line = (key: string, old: unknown, now: unknown) => teamChangeLine(change({ id: 1, key, label: 'L', old, new: now }), []);
    expect(line('goal_review_enabled', null, false)).toContain('L: On to Off');
    expect(line('goal_review_model', 'auto', 'claude-opus-5-5')).toContain('L: Automatic to claude-opus-5-5');
  });
});
