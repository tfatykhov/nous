import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { render, screen, fireEvent, waitFor, cleanup, within } from '@testing-library/svelte';
import { readFileSync } from 'node:fs';
import { join } from 'node:path';
import Limits from './Limits.svelte';
import { initRouter } from '../lib/router';
import { markupOf, scriptBlocks } from '../lib/testing/css';
import { NOT_LOADED_MESSAGE, TURNS, change, entriesAnswer, switchRow, limitRow, limitsAnswer, toolRow, toolsAnswer } from '../lib/testing/autonomyFixtures';
import type { LimitRow, ToolRow } from '../lib/autonomy_settings';

// F115: the Limits and tools screen over the /autonomy routes. The fixtures have the shapes
// nous/api/autonomy_routes.py answers with; every value is made up.

type Answer = [number, unknown];
type Call = { url: string; method: string; body: unknown; type: string | null };
let calls: Call[] = [];
let handlers: Record<string, (body: unknown) => Answer> = {};

function install() {
  vi.stubGlobal('fetch', vi.fn(async (url: string, init: RequestInit = {}) => {
    const method = init.method ?? 'GET';
    const raw = typeof init.body === 'string' ? init.body : undefined;
    const body = raw === undefined ? undefined : JSON.parse(raw);
    const type = (init.headers as Record<string, string> | undefined)?.['Content-Type'] ?? null;
    calls.push({ url, method, body, type });
    const handler = handlers[`${method} ${url}`];
    const [status, payload] = handler ? handler(body) : [500, { error: `unexpected ${method} ${url}` }];
    if (status === 0) throw new TypeError('Failed to fetch');
    return new Response(payload === undefined ? '' : JSON.stringify(payload), { status });
  }));
}

let limits: LimitRow[] = [];
let tools: ToolRow[] = [];
function serve(over: { limits?: LimitRow[]; tools?: ToolRow[] } = {}) {
  limits = over.limits ?? [TURNS(), limitRow()];
  tools = over.tools ?? [
    toolRow(),
    toolRow({ name: 'bash', summary: 'Run a shell command.', group: 'writing', classes: ['Changes things in Nous'] }),
    toolRow({
      name: 'send_email', summary: 'Send an email.', group: 'reaching_outside', classes: ['Reaches outside Nous'],
      setting: 'denied', source: 'server', locked: true,
      not_offered: [
        { place: 'chain_decisions', why: 'A chain keeps to a fixed set of tools that act inside Nous.' },
        { place: 'chain_work', why: 'A chain keeps to a fixed set of tools that act inside Nous.' },
      ],
    }),
  ];
  handlers['GET /autonomy/limits'] = () => [200, limitsAnswer(limits)];
  handlers['GET /autonomy/log?kind=limits'] = () => [200, { enabled: true, changes: [change()] }];
  handlers['GET /autonomy/log?kind=tools'] = () =>
    [200, { enabled: true, changes: [change({ key: 'tool_guard:background:web_search', label: null, tool: 'web_search', new: 'denied', actor: 'owner' })] }];
  handlers['GET /autonomy/tools'] = () => [200, toolsAnswer(tools)];
  handlers['GET /autonomy/entries'] = () => [200, entriesAnswer()];
}

const go = (hash: string) => { location.hash = hash; initRouter(); };
const sent = (method: string) => calls.filter((c) => c.method === method);
const rowOf = (label: string) => screen.getByLabelText(label).closest('li') as HTMLElement;

beforeEach(() => {
  calls = [];
  handlers = {};
  install();
  serve();
  go('#/limits');
});
afterEach(() => { cleanup(); vi.unstubAllGlobals(); });

describe('Limits and tools: the numbers of teams', () => {
  it('are not among the limits: the tab says where they are', async () => {
    serve({ limits: [limitRow(), limitRow({ key: 'team_size_default', label: 'Members of a team' })] });
    render(Limits);
    expect(await screen.findByText('The numbers of teams are on the Team tab.')).toBeTruthy();
    expect(screen.queryByText('Members of a team')).toBeNull();
    cleanup();
    serve();
    render(Limits);
    await screen.findByText('Limits of background work');
    expect(screen.queryByText('The numbers of teams are on the Team tab.')).toBeNull();
  });
});

describe('Limits and tools: the limits', () => {
  it('shows the card, and each row what it limits, its range, where its value comes from and when it applies', async () => {
    render(Limits);
    expect(screen.getByRole('heading', { level: 1, name: 'Limits and tools' })).toBeTruthy();
    expect(screen.getByText(/You can set each limit within the range shown, and each change is recorded\./)).toBeTruthy();
    expect(screen.queryByText(/always win/)).toBeNull();
    const input = (await screen.findByLabelText('Tool calls per background task')) as HTMLInputElement;
    expect(input.value).toBe('50');
    const row = rowOf('Tool calls per background task');
    expect(within(row).getByText('From 1 to 200 tool calls')).toBeTruthy();
    expect(within(row).getByText(/^How many tool calls one run of a background task may make/)).toBeTruthy();
    expect(within(row).getByText("Server's value: 50.")).toBeTruthy();
    expect(within(row).getByText('From the next task that starts.')).toBeTruthy();
    expect(within(row).getByText('tool calls')).toBeTruthy(); // the unit beside the input
    expect(within(rowOf('Rounds of tool use per turn')).getByText(/in chat and in background work alike\./)).toBeTruthy();
    expect(screen.getByText('The server sets no ceiling.')).toBeTruthy();
    // no "Use the server's value" while the value is the host's
    expect(within(row).queryByRole('button', { name: /Use the server's value/ })).toBeNull();
    // the last changes of the limits, in words, with who made them
    expect(screen.getByText("Tool calls per background task: the server's value to 80, from the dashboard, Nov 16 14:31 UTC")).toBeTruthy();
    expect(calls.map((c) => c.url)).toContain('/autonomy/log?kind=limits');
    expect(calls.map((c) => c.url)).not.toContain('/autonomy/log?kind=tools');
  });

  it('a lowered value, a ceiling and a host value equal to its ceiling say so once', async () => {
    serve({
      limits: [
        TURNS({ host_value: 600, baseline: 300, value: 300, ceiling: 300, source: 'clamped' }),
        limitRow({ host_value: 60, baseline: 60, value: 60, ceiling: 60 }),
      ],
    });
    handlers['GET /autonomy/limits'] = () => [200, limitsAnswer(limits, { ceilings_set: true })];
    render(Limits);
    await screen.findByLabelText('Tool calls per background task');
    expect(within(rowOf('Rounds of tool use per turn')).getByText("Server's value 600, lowered to its ceiling of 300.")).toBeTruthy();
    expect(within(rowOf('Tool calls per background task')).getByText("Server's value: 60. Ceiling: 60.")).toBeTruthy();
    expect(screen.queryByText(/Lowered by the server/)).toBeNull();
    expect(screen.queryByText('The server sets no ceiling.')).toBeNull();
  });

  it('a save sends PUT with the whole number as JSON and says what it does', async () => {
    handlers['PUT /autonomy/limits/subtask_tool_call_limit'] = (body) => {
      limits = [TURNS(), limitRow({ value: (body as { value: number }).value, source: 'owner' })];
      return [200, { enabled: true, changed: true, limit: limits[1] }];
    };
    render(Limits);
    const input = await screen.findByLabelText('Tool calls per background task');
    const save = within(rowOf('Tool calls per background task')).getByRole('button', { name: 'Save Tool calls per background task' });
    expect((save as HTMLButtonElement).disabled).toBe(true); // nothing typed yet
    await fireEvent.input(input, { target: { value: '100' } });
    await fireEvent.click(save);
    const said = await screen.findByText('This lets background tasks do more: up to 100 tool calls per run.');
    expect(sent('PUT')).toEqual([{ url: '/autonomy/limits/subtask_tool_call_limit', method: 'PUT', body: { value: 100 }, type: 'application/json' }]);
    await waitFor(() => expect(document.activeElement).toBe(said));
    const row = rowOf('Tool calls per background task');
    expect(within(row).getByText("Your value. The server's value is 50.")).toBeTruthy();
    expect(within(row).getByRole('button', { name: "Use the server's value for Tool calls per background task" })).toBeTruthy();
  });

  it('lowering says it stops sooner', async () => {
    handlers['PUT /autonomy/limits/subtask_tool_call_limit'] = () => {
      limits = [TURNS(), limitRow({ value: 10, source: 'owner' })];
      return [200, { enabled: true, changed: true, limit: limits[1] }];
    };
    render(Limits);
    const input = await screen.findByLabelText('Tool calls per background task');
    await fireEvent.input(input, { target: { value: '10' } });
    await fireEvent.keyDown(input, { key: 'Enter' });
    expect(await screen.findByText('This stops background tasks sooner.')).toBeTruthy();
  });

  it('a refused change shows the server\'s sentence and keeps what was typed', async () => {
    handlers['PUT /autonomy/limits/subtask_tool_call_limit'] = () =>
      [400, { error: 'Tool calls per background task must be a whole number from 1 to 200 (tool calls).' }];
    render(Limits);
    const input = (await screen.findByLabelText('Tool calls per background task')) as HTMLInputElement;
    await fireEvent.input(input, { target: { value: '500' } });
    await fireEvent.click(within(rowOf('Tool calls per background task')).getByRole('button', { name: /^Save/ }));
    const said = await screen.findByText('Tool calls per background task must be a whole number from 1 to 200 (tool calls).');
    expect(said.getAttribute('role')).toBe('alert');
    expect(input.value).toBe('500');
    expect(screen.queryByText('error')).toBeNull();
  });

  it('a value that is not a whole number is sent as typed, and the server says why not', async () => {
    let got: unknown;
    handlers['PUT /autonomy/limits/subtask_tool_call_limit'] = (body) => {
      got = body;
      return [400, { error: 'Tool calls per background task must be a whole number from 1 to 200 (tool calls).' }];
    };
    render(Limits);
    const input = await screen.findByLabelText('Tool calls per background task');
    await fireEvent.input(input, { target: { value: '12.5' } });
    await fireEvent.click(within(rowOf('Tool calls per background task')).getByRole('button', { name: /^Save/ }));
    await screen.findByText(/must be a whole number/);
    expect(got).toEqual({ value: '12.5' });
  });

  it("\"Use the server's value\" sends DELETE as JSON", async () => {
    serve({ limits: [TURNS(), limitRow({ value: 80, source: 'owner' })] });
    handlers['DELETE /autonomy/limits/subtask_tool_call_limit'] = () => {
      limits = [TURNS(), limitRow()];
      return [200, { enabled: true, changed: true, limit: limits[1] }];
    };
    render(Limits);
    await screen.findByLabelText('Tool calls per background task');
    await fireEvent.click(screen.getByRole('button', { name: "Use the server's value for Tool calls per background task" }));
    expect(await screen.findByText("Back to the server's value: 50 tool calls.")).toBeTruthy();
    expect(sent('DELETE')).toEqual([{ url: '/autonomy/limits/subtask_tool_call_limit', method: 'DELETE', body: undefined, type: 'application/json' }]);
  });

  it('the settings off show a card naming the host setting', async () => {
    handlers['GET /autonomy/limits'] = () => [200, { enabled: false }];
    handlers['GET /autonomy/log'] = () => [200, { enabled: false }];
    render(Limits);
    expect(await screen.findByRole('heading', { name: 'Autonomy settings are off on this server.' })).toBeTruthy();
    expect(screen.getByText(/NOUS_AUTONOMY_SETTINGS_ENABLED=true/)).toBeTruthy();
    expect(screen.queryByRole('textbox')).toBeNull();
  });

  it('a save of the value already saved says so', async () => {
    // Another tab saved 80 meanwhile: this one still shows the host's 50, and its save of 80 changes nothing.
    handlers['PUT /autonomy/limits/subtask_tool_call_limit'] = () =>
      [200, { enabled: true, changed: false, limit: limitRow({ value: 80, source: 'owner' }) }];
    render(Limits);
    const input = await screen.findByLabelText('Tool calls per background task');
    await fireEvent.input(input, { target: { value: '80' } });
    await fireEvent.click(within(rowOf('Tool calls per background task')).getByRole('button', { name: /^Save/ }));
    expect(await screen.findByText('That was already the saved value.')).toBeTruthy();
    expect(sent('PUT').map((c) => c.body)).toEqual([{ value: 80 }]);
  });

  it('a write while the saved settings could not be read shows the server\'s sentence', async () => {
    handlers['PUT /autonomy/limits/subtask_tool_call_limit'] = () =>
      [503, { error: 'The saved settings could not be read, so nothing can be changed until they can.' }];
    render(Limits);
    const input = await screen.findByLabelText('Tool calls per background task');
    await fireEvent.input(input, { target: { value: '70' } });
    await fireEvent.click(within(rowOf('Tool calls per background task')).getByRole('button', { name: /^Save/ }));
    const said = await screen.findByText('The saved settings could not be read, so nothing can be changed until they can.');
    expect(said.getAttribute('role')).toBe('alert');
  });

  it('settings that could not be read show the server\'s sentence and no row, and Retry reads again', async () => {
    let reads = 0;
    handlers['GET /autonomy/limits'] = () => {
      reads += 1;
      return reads === 1 ? [200, { enabled: true, loaded: false, message: NOT_LOADED_MESSAGE }] : [200, limitsAnswer(limits)];
    };
    render(Limits);
    // The server's sentence once, as what the section is about; nothing repeats it.
    const said = await screen.findByText(NOT_LOADED_MESSAGE);
    expect(said.closest('section')?.getAttribute('aria-labelledby')).toBe(said.id);
    expect(screen.queryAllByText(/^The saved settings could not be read/)).toHaveLength(1);
    expect(screen.queryByRole('textbox')).toBeNull();
    expect(calls.map((c) => c.url)).not.toContain('/autonomy/log?kind=limits');
    const retry = screen.getAllByRole('button', { name: 'Retry' }).find((b) => b.closest('section'));
    await fireEvent.click(retry as HTMLElement);
    expect(await screen.findByLabelText('Tool calls per background task')).toBeTruthy();
    expect(reads).toBe(2);
  });

  it('the header says when the last read was, or what failed with a Retry, and no shared badge', async () => {
    render(Limits);
    await screen.findByLabelText('Tool calls per background task');
    const head = document.querySelector('header.view-head') as HTMLElement;
    expect(within(head).getByText(/^Read at \d\d:\d\d UTC\.$/)).toBeTruthy();
    expect(within(head).getByRole('button', { name: 'Refresh' })).toBeTruthy();
    expect(head.textContent).not.toMatch(/retrying|updated|ago/);
    handlers['GET /autonomy/limits'] = () => [500, { error: 'The request could not be processed.' }];
    await fireEvent.click(within(head).getByRole('button', { name: 'Refresh' }));
    expect(await within(head).findByText(
      'Could not read the limits: The request could not be processed. What is shown is from the last read.',
    )).toBeTruthy();
    serve();
    await fireEvent.click(within(head).getByRole('button', { name: 'Retry' }));
    expect(await within(head).findByText(/^Read at /)).toBeTruthy();
  });

  it('a 403 asks for the sign-in, in words', async () => {
    handlers['GET /autonomy/limits'] = () => [403, { error: 'forbidden' }];
    render(Limits);
    expect(await screen.findByText('Sign in through the login page to see and change these settings.')).toBeTruthy();
    expect(screen.queryByText('forbidden')).toBeNull();
  });
});

describe('Limits and tools: the tools', () => {
  beforeEach(() => go('#/limits/tools'));

  it('groups the tools and gives each two words, the locked one disabled with its reason', async () => {
    render(Limits);
    expect(await screen.findByRole('heading', { name: 'Reading' })).toBeTruthy();
    expect(screen.getByRole('heading', { name: 'Writing' })).toBeTruthy();
    expect(screen.getByRole('heading', { name: 'Reaching outside' })).toBeTruthy();
    const web = screen.getByText('web_search').closest('li') as HTMLElement;
    const radios = within(web).getAllByRole('radio') as HTMLInputElement[];
    expect(radios.map((r) => r.closest('label')?.textContent?.trim())).toEqual(['Allowed', 'Not allowed']);
    expect(radios[0].checked).toBe(true);
    expect(within(web).getByText('Reads only, and brings in outside text.')).toBeTruthy();
    // With the call log off, the tab says so once, not on every tool.
    expect(within(web).queryByText('Background calls are not recorded on this server.')).toBeNull();
    expect(screen.getAllByText('Background calls are not recorded on this server.')).toHaveLength(1);
    const mail = screen.getByText('send_email').closest('li') as HTMLElement;
    expect(within(mail).getByText('Locked by the server')).toBeTruthy();
    for (const r of within(mail).getAllByRole('radio') as HTMLInputElement[]) expect(r.disabled).toBe(true);
    expect((within(mail).getByRole('radio', { name: 'Not allowed' }) as HTMLInputElement).checked).toBe(true);
    expect(within(mail).getByText(
      'Not offered here: Chain decisions, Work in a chain: A chain keeps to a fixed set of tools that act inside Nous.',
    )).toBeTruthy();
  });

  it('Not allowed sends PUT {"setting": "denied"}; Allowed returns the tool to the default with DELETE', async () => {
    handlers['PUT /autonomy/tools/web_search'] = () => {
      tools = [toolRow({ setting: 'denied', source: 'owner' }), ...tools.slice(1)];
      return [200, { enabled: true, changed: true, tool: tools[0] }];
    };
    handlers['DELETE /autonomy/tools/web_search'] = () => {
      tools = [toolRow(), ...tools.slice(1)];
      return [200, { enabled: true, changed: true, tool: tools[0] }];
    };
    render(Limits);
    await screen.findByText('web_search');
    let web = screen.getByText('web_search').closest('li') as HTMLElement;
    await fireEvent.click(within(web).getByRole('radio', { name: 'Not allowed' }));
    const said = await screen.findByText('web_search is not allowed for background work now.');
    expect(sent('PUT')).toEqual([{ url: '/autonomy/tools/web_search', method: 'PUT', body: { setting: 'denied' }, type: 'application/json' }]);
    await waitFor(() => expect(document.activeElement).toBe(said));
    web = screen.getByText('web_search').closest('li') as HTMLElement;
    expect((within(web).getByRole('radio', { name: 'Not allowed' }) as HTMLInputElement).checked).toBe(true);
    await fireEvent.click(within(web).getByRole('radio', { name: 'Allowed' }));
    expect(await screen.findByText('web_search is allowed for background work again.')).toBeTruthy();
    expect(sent('DELETE')).toEqual([{ url: '/autonomy/tools/web_search', method: 'DELETE', body: undefined, type: 'application/json' }]);
  });

  it('a refused tool change shows the server\'s sentence and keeps the setting it had', async () => {
    handlers['PUT /autonomy/tools/web_search'] = () => [409, { error: 'web_search is locked by the server and cannot be changed here.' }];
    render(Limits);
    await screen.findByText('web_search');
    const web = screen.getByText('web_search').closest('li') as HTMLElement;
    await fireEvent.click(within(web).getByRole('radio', { name: 'Not allowed' }));
    expect(await screen.findByText('web_search is locked by the server and cannot be changed here.')).toBeTruthy();
    expect((within(web).getByRole('radio', { name: 'Allowed' }) as HTMLInputElement).checked).toBe(true);
  });

  it('the filter and the search', async () => {
    tools = [];
    serve({
      tools: [
        toolRow(),
        toolRow({ name: 'bash', summary: 'Run a shell command.', group: 'writing', setting: 'denied', source: 'owner' }),
        toolRow({ name: 'read_file', summary: 'Read a file.', group: 'reading' }),
      ],
    });
    render(Limits);
    await screen.findByText('web_search');
    await fireEvent.click(screen.getByRole('button', { name: 'Changed' }));
    expect(screen.queryByText('web_search')).toBeNull();
    expect(screen.getByText('bash')).toBeTruthy();
    await fireEvent.click(screen.getByRole('button', { name: 'All' }));
    await fireEvent.input(screen.getByLabelText('Search tools'), { target: { value: 'FILE' } });
    expect(screen.getByText('read_file')).toBeTruthy();
    expect(screen.queryByText('web_search')).toBeNull();
    await fireEvent.input(screen.getByLabelText('Search tools'), { target: { value: 'nothing like it' } });
    expect(screen.getByText('No tool matches.')).toBeTruthy();
  });

  it('calls are counted when the server records them', async () => {
    handlers['GET /autonomy/tools'] = () =>
      [200, toolsAnswer([toolRow({ calls_30d: 3, last_call: '2026-11-16T14:31:00+00:00' })], { recorded: true })];
    render(Limits);
    expect(await screen.findByText('3 background calls in 30 days, the last Nov 16 14:31 UTC.')).toBeTruthy();
  });

  it('says where Not allowed applies, from the server\'s list, what is not listed, and the tool changes', async () => {
    render(Limits);
    await screen.findByText('web_search');
    expect(screen.getByText(/^Not allowed applies to background tasks, workflow steps, scheduled tasks, chain decisions,/)).toBeTruthy();
    expect(
      screen.getByText(
        /a chat or MCP turn in a session background work started\. It does not apply to chat in an ordinary session, an MCP call from another agent in an ordinary session, a tap on a companion card, and an action you approved\.$/,
      ),
    ).toBeTruthy();
    expect(screen.getByText(/a newly added server's tools start Allowed\.$/)).toBeTruthy();
    expect(screen.getByText("web_search: default to Not allowed, with the owner's secret, Nov 16 14:31 UTC")).toBeTruthy();
    expect(calls.map((c) => c.url)).toContain('/autonomy/log?kind=tools');
    expect(calls.map((c) => c.url)).not.toContain('/autonomy/log?kind=limits');
  });

  it('the places come from the answer, not from the screen', async () => {
    handlers['GET /autonomy/tools'] = () => [
      200,
      toolsAnswer(tools, {
        held_in: ['scheduled tasks', 'chain decisions'],
        not_held: ['chat'],
        locked_also_in: ['a tap on a companion card'],
        locks_set: true,
      }),
    ];
    render(Limits);
    expect(
      await screen.findByText('Not allowed applies to scheduled tasks and chain decisions. It does not apply to chat.'),
    ).toBeTruthy();
    expect(
      screen.getByText('A tool the server locks is off in the same places, and also for a tap on a companion card.'),
    ).toBeTruthy();
  });

  it('where a locked tool is off is said only when the server locks a tool', async () => {
    render(Limits);
    expect(await screen.findByText(/^Not allowed applies to background tasks,/)).toBeTruthy();
    expect(screen.queryByText(/^A tool the server locks is off/)).toBeNull();
  });

  it('a tool setting already saved says so', async () => {
    handlers['PUT /autonomy/tools/web_search'] = () => [200, { enabled: true, changed: false, tool: toolRow({ setting: 'denied', source: 'owner' }) }];
    render(Limits);
    await screen.findByText('web_search');
    const web = screen.getByText('web_search').closest('li') as HTMLElement;
    await fireEvent.click(within(web).getByRole('radio', { name: 'Not allowed' }));
    expect(await screen.findByText('That was already the saved setting.')).toBeTruthy();
  });

  it('tool settings that could not be read show the server\'s sentence and no tool, and Retry reads again', async () => {
    let reads = 0;
    handlers['GET /autonomy/tools'] = () => {
      reads += 1;
      return reads === 1 ? [200, { enabled: true, loaded: false, message: NOT_LOADED_MESSAGE }] : [200, toolsAnswer(tools)];
    };
    handlers['GET /autonomy/entries'] = () => [200, { enabled: true, loaded: false, message: NOT_LOADED_MESSAGE }];
    render(Limits);
    expect(await screen.findByText(NOT_LOADED_MESSAGE)).toBeTruthy();
    expect(screen.queryByRole('radio')).toBeNull();
    expect(screen.queryByText('web_search')).toBeNull();
    const retry = screen.getAllByRole('button', { name: 'Retry' }).find((b) => b.closest('section'));
    await fireEvent.click(retry as HTMLElement);
    expect(await screen.findByText('web_search')).toBeTruthy();
    expect(reads).toBe(2);
  });

  it('the tool guard off shows a card naming both host settings', async () => {
    handlers['GET /autonomy/tools'] = () => [200, { enabled: false }];
    handlers['GET /autonomy/entries'] = () => [200, { enabled: false }];
    render(Limits);
    expect(await screen.findByRole('heading', { name: 'The tool guard is off on this server.' })).toBeTruthy();
    expect(screen.getByText(/NOUS_TOOL_GUARD_ENABLED=true, with NOUS_AUTONOMY_SETTINGS_ENABLED=true/)).toBeTruthy();
    expect(screen.queryByRole('radio')).toBeNull();
  });

  it('the sub views are links built by the router, the current one marked', async () => {
    render(Limits);
    const nav = screen.getByRole('navigation', { name: 'Limits and tools views' });
    const links = within(nav).getAllByRole('link');
    expect(links.map((a) => [a.textContent, a.getAttribute('href')])).toEqual([
      ['Limits', '#/limits'], ['Tools', '#/limits/tools'], ['Commitments', '#/limits/commitments'], ['Team', '#/limits/team'], ['Sandbox', '#/limits/sandbox'], ['Tool loading', '#/limits/loading'],
    ]);
    expect(links[1].getAttribute('aria-current')).toBe('page');
  });
});

describe('Limits and tools: the source', () => {
  const FILES = ['Limits.svelte', 'limits/Commitments.svelte', 'limits/LimitsTab.svelte', 'limits/Tools.svelte', 'limits/OwnerSends.svelte', 'limits/Team.svelte'];
  it.each(FILES)('%s: no raw HTML, no hand-written link, no colour literal, no raw fetch', (file) => {
    const src = readFileSync(join(__dirname, file), 'utf-8');
    expect(src).not.toMatch(/\{@html/);
    expect(markupOf(src)).not.toMatch(/href=\{?\s*["'`]#\//);
    expect(src).not.toMatch(/#[0-9a-fA-F]{3,8}\b(?![\w-])/);
    expect(scriptBlocks(src)).not.toMatch(/\bfetch\(/);
  });

  it.each(['limits/LimitsTab.svelte', 'limits/Tools.svelte', 'limits/Team.svelte'])('%s: no shared badge; the read line, then one Refresh or Retry', (file) => {
    const markup = markupOf(readFileSync(join(__dirname, file), 'utf-8'));
    expect(markup).not.toMatch(/<StaleBadge/);
    const head = markup.slice(markup.indexOf('<header'), markup.indexOf('</header>'));
    expect(head.indexOf('class="read-state"')).toBeGreaterThan(-1);
    expect(head.indexOf('class="read-state"')).toBeLessThan(head.indexOf('<Button'));
    expect(head.match(/<Button/g)).toHaveLength(1);
    expect(head).toMatch(/RETRY_LABEL : REFRESH_LABEL/);
  });

  it('the requests go through apiRequest only', () => {
    const lib = readFileSync(join(__dirname, '../lib/autonomy_settings.ts'), 'utf-8');
    expect(lib).not.toMatch(/\bfetch\(/);
    expect(lib.match(/apiRequest</g)?.length).toBe(9);
  });
});

describe('Commitments', () => {
  const interval = {
    key: 'promise_watcher_interval_seconds', label: 'Minutes between checks', card: 'Commitments',
    type: 'int', low: 60, high: 3600, unit: 'seconds', value: 300, server_value: 300, default: 300,
    applies: 'at_once', source: 'default', last_change: null, saved: null,
  };
  const reportLabel = 'Follow up promises in workflow reports';
  const tidyLabel = 'Close leftover promises when their work ends';
  const wakeLabel = 'Act on overdue promises';
  function open(ready: boolean, following = false, tab = 'commitments') {
    go('#/limits/' + tab);
    serve({ limits: [TURNS(), limitRow({ key: 'promise_wake_max_per_day', label: 'Promise wake-ups a day' })] });
    const wake = switchRow({ key: 'promise_wake_mode', value: 'on', label: wakeLabel });
    const reports = switchRow({ key: 'promise_reports_mode', value: following ? 'on' : 'off', label: reportLabel });
    const tidy = switchRow({ key: 'promise_tidy_mode', label: tidyLabel });
    handlers['GET /autonomy/entries'] = () => [200, entriesAnswer([switchRow(), wake, reports, tidy])];
    handlers['PUT /autonomy/entries/promise_reports_mode'] = (body) => {
      if (!(body as { confirm: boolean }).confirm) {
        return [409, { needs_confirm: true, error: 'The usual approval settings still apply.' }];
      }
      reports.value = 'on';
      return [200, { enabled: true, changed: true, entry: reports }];
    };
    handlers['PUT /autonomy/entries/promise_tidy_mode'] = () => {
      tidy.value = 'on';
      return [200, { enabled: true, changed: true, entry: tidy }];
    };
    handlers['GET /autonomy/settings'] = () => [200, { enabled: true, loaded: true, settings: [interval] }];
    handlers['GET /commitments/status'] = () => [200, {
      checks: [{ key: 'heartbeat', label: ready ? 'Heartbeat is running' : 'Heartbeat is not running',
        ok: ready, detail: '', fix: 'NOUS_HEARTBEAT_ENABLED (server setting, needs a restart)' }],
      can_act: ready, last_check_at: '2026-12-21T15:00:00Z', next_check_at: '2026-12-21T15:05:00Z',
      quiet_start: 23, quiet_end: 6, in_quiet_hours: false, wakes_today: 1, wakes_limit: 5,
      counts: { waiting_on_you: 10, not_due: 3, overdue_unhandled: 2, covered: 1, woken_running: 0, woken_done: 2,
        woken_failed: 0, reminded: 0, closed_30d: { owner_done: 4 }, background: 95, work_ended: 52 },
      reports: { on: reports.value === 'on', since: reports.value === 'on' ? '2026-12-21T12:00:00Z' : null,
        counts: { waiting_on_you: 0, not_due: 1, overdue_unhandled: 3, covered: 0, woken_running: 1, woken_done: 0,
          woken_failed: 1, reminded: 0, closed_30d: { repeat: 4 } } },
    }];
    render(Limits);
  }

  it('keeps the switch on and explains the missing dependency under it', async () => {
    open(false);
    const section = within(await screen.findByRole('region', { name: 'Automatic work' }));
    expect(section.getByRole('radio', { name: 'On', checked: true })).toBeTruthy();
    expect(section.getByText('Automatic work is on, but Nous cannot start it yet.')).toBeTruthy();
    expect(section.getByText('Heartbeat is not running')).toBeTruthy();
    expect(section.getByText(/NOUS_HEARTBEAT_ENABLED \(server setting, needs a restart\)/)).toBeTruthy();
    expect(screen.queryByText(switchRow().label)).toBeNull();
    expect(sent('PUT')).toEqual([]);
  });

  it('shows status, quiet hours, daily usage and separate chat and background counts', async () => {
    open(true);
    expect(await screen.findByText('Ready to act')).toBeTruthy();
    expect(screen.getByText(/Last check .*15:00 UTC.*Next check .*15:05 UTC/)).toBeTruthy();
    expect(screen.getByText(/1 of 5 promises allowed today/)).toBeTruthy();
    expect(screen.getByText(/Quiet hours 23:00 to 06:00 UTC/)).toBeTruthy();
    expect(screen.getByRole('link', { name: 'Heartbeat settings' }).getAttribute('href')).toBe('#/settings/heartbeat-alerts-and-companion/heartbeat');
    expect(screen.getByText('Overdue and unhandled').nextElementSibling?.textContent).toBe('2');
    expect(screen.getByText('You marked done').nextElementSibling?.textContent).toBe('4');
    const background = within(screen.getByRole('region', { name: 'From other background work (not watched)' }));
    expect(background.getByText('Still open').nextElementSibling?.textContent).toBe('95');
    expect(background.getByText('Its work ended').nextElementSibling?.textContent).toBe('52');
    expect(screen.getByText('Not followed up. Switch it on above.')).toBeTruthy();
    expect(await screen.findByLabelText('Promise wake-ups a day')).toBeTruthy();
    expect(screen.queryByLabelText(TURNS().label)).toBeNull();
  });

  it('confirms following reports, then shows its own counts and keeps the warning under just the wake switch', async () => {
    open(false);
    const section = within(await screen.findByRole('region', { name: 'Automatic work' }));
    const reports = within(section.getByRole('group', { name: reportLabel }));
    const tidy = within(section.getByRole('group', { name: tidyLabel }));
    expect(section.getAllByRole('group').map((g) => g.querySelector('legend')?.textContent)).toEqual(
      [wakeLabel, reportLabel, tidyLabel],
    );
    await fireEvent.click(reports.getByRole('radio', { name: 'On' }));
    expect(await section.findByText('The usual approval settings still apply.')).toBeTruthy();
    expect(await reports.findByRole('radio', { name: 'Off', checked: true })).toBeTruthy();
    await fireEvent.click(section.getByRole('button', { name: 'Turn on' }));
    const workflow = within(screen.getByRole('region', { name: 'From workflow reports' }));
    expect((await workflow.findByText('Same as an earlier promise')).nextElementSibling?.textContent).toBe('4');
    expect(workflow.getByText('Overdue and unhandled').nextElementSibling?.textContent).toBe('3');
    const chats = within(screen.getByRole('region', { name: 'From chats' }));
    expect(chats.getByText('Overdue and unhandled').nextElementSibling?.textContent).toBe('2');
    expect(chats.queryByText('Its work ended')).toBeNull();
    expect(workflow.queryByText('Its work ended')).toBeNull();
    expect(await section.findByText('On. Nous follows up promises in new workflow reports.')).toBeTruthy();
    await fireEvent.click(tidy.getByRole('radio', { name: 'On' }));
    expect(await section.findByText('On. The next check will close leftover promises from work that has ended.')).toBeTruthy();
    expect(await tidy.findByRole('radio', { name: 'On', checked: true })).toBeTruthy();
    expect(section.getAllByText('Automatic work is on, but Nous cannot start it yet.')).toHaveLength(1);
    expect(sent('PUT').map((c) => c.body)).toEqual([
      { value: 'on', confirm: false }, { value: 'on', confirm: true }, { value: 'on', confirm: false },
    ]);
  });

  it('keeps all three commitment switches out of Tools', async () => {
    open(true, true, 'tools');
    await screen.findByRole('group', { name: switchRow().label });
    for (const name of [wakeLabel, reportLabel, tidyLabel]) expect(screen.queryByRole('group', { name })).toBeNull();
  });

  it('edits the interval in minutes and saves seconds', async () => {
    handlers['PUT /autonomy/settings/promise_watcher_interval_seconds'] = () =>
      [200, { enabled: true, changed: true, setting: { ...interval, value: 450 } }];
    open(true);
    const input = await screen.findByLabelText(interval.label) as HTMLInputElement;
    expect(input.value).toBe('5');
    await fireEvent.input(input, { target: { value: '7.5' } });
    await fireEvent.click(screen.getByRole('button', { name: 'Save Minutes between checks' }));
    await waitFor(() => expect(sent('PUT')[0]?.body).toMatchObject({ value: 450 }));
  });
});
