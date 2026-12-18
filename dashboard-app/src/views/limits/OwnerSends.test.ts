import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { render, screen, fireEvent, waitFor, cleanup, within } from '@testing-library/svelte';
import Limits from '../Limits.svelte';
import { initRouter } from '../../lib/router';
import {
  NOT_LOADED_MESSAGE, SWITCH_SENTENCE, addressesRow, change, checksRow, entriesAnswer, switchRow, toolRow, toolsAnswer,
} from '../../lib/testing/autonomyFixtures';
import { changeLine, type EntryRow } from '../../lib/autonomy_settings';

// What Nous asks the owner first, on the Tools tab, over the /autonomy/entries routes: the fixtures have the shapes
// nous/api/autonomy_routes.py answers with, and the stand-in server asks for a confirmation as the store does.

type Answer = [number, unknown];
let calls: { method: string; url: string; body: unknown }[] = [];
let handlers: Record<string, (body: unknown) => Answer> = {};
let rows: EntryRow[] = [];

const SWITCH = 'Send files and mail to me without asking';
const CHECKS = 'Check that a request can run before asking me';
const AUTO = 'auto_approval_mode';
const AUTO_WARNING = 'Allow pending and new requests to run automatically?';
const DANA = 'dana@example.com';

function put(key: string) {
  return (body: unknown): Answer => {
    const { value, confirm } = body as { value: string | string[]; confirm: boolean };
    const row = rows.find((r) => r.key === key) as EntryRow;
    const before = row.value;
    const loosens = Array.isArray(value)
      ? value.some((item) => !before.includes(item))
      : (key === 'owner_sends_mode' || key === AUTO) && value === 'on' && before !== 'on';
    if (Array.isArray(value) && value.some((item) => !item.includes('@'))) {
      return [400, { error: 'Each entry of My addresses must be one email address, such as name@example.com.' }];
    }
    if (loosens && !confirm && key === AUTO) return [409, { error: AUTO_WARNING, needs_confirm: true }];
    if (loosens && !confirm) {
      return [409, { error: Array.isArray(value) ? `Mail to ${value.at(-1)} without asking.` : SWITCH_SENTENCE, needs_confirm: true }];
    }
    const entry: EntryRow = {
      ...row, value, source: 'owner',
      last_change: change({ key, label: row.label, tool: null, old: before, new: value, at: '2026-11-29T14:31:00+00:00' }),
    };
    rows = rows.map((r) => (r.key === key ? entry : r));
    return [200, { enabled: true, changed: true, entry }];
  };
}

beforeEach(() => {
  calls = [];
  rows = [switchRow(), addressesRow(), checksRow()];
  handlers = {
    'GET /autonomy/tools': () => [200, toolsAnswer([toolRow()])],
    'GET /autonomy/log?kind=tools': () => [200, { enabled: true, changes: [] }],
    'GET /autonomy/entries': () => [200, entriesAnswer(rows)],
    'PUT /autonomy/entries/owner_sends_mode': put('owner_sends_mode'),
    'PUT /autonomy/entries/owner_addresses': put('owner_addresses'),
    'PUT /autonomy/entries/auto_approval_mode': put(AUTO),
    'PUT /autonomy/entries/request_checks_mode': put('request_checks_mode'),
  };
  vi.stubGlobal('fetch', vi.fn(async (url: string, init: RequestInit = {}) => {
    const method = init.method ?? 'GET';
    const body = typeof init.body === 'string' ? JSON.parse(init.body) : undefined;
    calls.push({ method, url, body });
    const handler = handlers[`${method} ${url}`];
    const [status, payload] = handler ? handler(body) : [500, { error: `unexpected ${method} ${url}` }];
    return new Response(JSON.stringify(payload), { status });
  }));
  location.hash = '#/limits/tools';
  initRouter();
});
afterEach(() => { cleanup(); vi.unstubAllGlobals(); });

const puts = () => calls.filter((c) => c.method === 'PUT').map((c) => c.body);
async function card() {
  render(Limits);
  return (await screen.findByRole('heading', { name: 'Asking me' })).closest('section') as HTMLElement;
}
const off = () => document.getElementById('ent-owner_sends_mode-off') as HTMLInputElement;
const on = () => document.getElementById('ent-owner_sends_mode-on') as HTMLInputElement;

describe('Asking me: what the card shows', () => {
  it('stands before the tools, with the switch off, no address, and who changed each last', async () => {
    const section = await card();
    expect(within(section).getAllByText(SWITCH).length).toBeGreaterThan(0);
    expect(off().checked).toBe(true);
    expect(on().checked).toBe(false);
    expect(within(section).getByText(/Other recipients still need approval, which can be automatic\./)).toBeTruthy();
    expect(within(section).getByText('My addresses')).toBeTruthy();
    expect(within(section).getByText(/Other mail follows your approval settings\./)).toBeTruthy();
    expect(within(section).getByText("No address yet. An address must also be on the server's mail allowlist.")).toBeTruthy();
    expect(within(section).getAllByText('Not changed yet.').length).toBe(2);
    // The addresses stay under the switch they belong to, and the second switch is last.
    const labels = [...section.querySelectorAll('.label')].map((el) => el.textContent);
    expect(labels).toEqual([SWITCH, 'My addresses', CHECKS]);
    const tools = screen.getByRole('heading', { name: 'Reading' });
    expect(section.compareDocumentPosition(tools) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
    expect(within(section).getByRole('group', { name: SWITCH })).toBeTruthy();
    expect(within(section).getAllByRole('radio', { name: 'On' })[0]).toBe(on());
  });

  it('lists the saved addresses, one per line, and who saved them', async () => {
    rows = [
      switchRow({ value: 'on', source: 'owner' }),
      addressesRow({ value: [DANA, 'dana.work@example.org'], last_change: change({ key: 'owner_addresses', actor: 'proxy', at: '2026-11-29T14:31:00+00:00' }) }),
    ];
    const section = await card();
    expect(on().checked).toBe(true);
    const listed = within(within(section).getByRole('list', { name: 'My addresses' })).getAllByRole('listitem');
    expect(listed.map((li) => li.querySelector('.value')?.textContent)).toEqual([DANA, 'dana.work@example.org']);
    expect(within(section).getByText('Changed from the dashboard, Nov 29 14:31 UTC.')).toBeTruthy();
  });

  it('marks on its own row each saved address the mail tool would refuse now', async () => {
    const other = 'dana.work@example.org';
    const refusedText = "Mail here is refused now: it is not on the server's mail allowlist.";
    rows = [switchRow(), addressesRow({ value: [DANA, other], refused_now: [other] }), checksRow()];
    const section = await card();
    const [first, second] = within(within(section).getByRole('list', { name: 'My addresses' })).getAllByRole('listitem');
    expect(within(first).queryByText(refusedText)).toBeNull();
    expect(within(second).getByText(refusedText)).toBeTruthy();
    expect(within(second).getByText(other)).toBeTruthy();
    expect(within(section).getAllByText(refusedText)).toHaveLength(1);
  });

  it('is shown with the tool guard off, and not while the settings are off or could not be read', async () => {
    handlers['GET /autonomy/tools'] = () => [200, { enabled: false }];
    expect(await card()).toBeTruthy();
    expect(screen.getByText('The tool guard is off on this server.')).toBeTruthy();
    cleanup();
    for (const answer of [{ enabled: false }, { enabled: true, loaded: false, message: NOT_LOADED_MESSAGE }]) {
      handlers['GET /autonomy/entries'] = () => [200, answer];
      render(Limits);
      await screen.findByText('The tool guard is off on this server.');
      expect(screen.queryByRole('heading', { name: 'Asking me' })).toBeNull();
      cleanup();
    }
  });

  it('says a failed read in its place and keeps the tools', async () => {
    handlers['GET /autonomy/entries'] = () => [500, { error: 'The request could not be processed.' }];
    render(Limits);
    expect((await screen.findByRole('alert')).textContent).toBe(
      'Could not read the settings for asking you: The request could not be processed.');
    expect(screen.getByText('web_search')).toBeTruthy();
  });

  it('shows what the server sends as text', async () => {
    rows = [switchRow({ description: '<b>bold</b>' }), addressesRow()];
    const section = await card();
    expect(within(section).getByText('<b>bold</b>')).toBeTruthy();
    expect(section.querySelector('b')).toBeNull();
  });
});

describe('Asking me: the switch', () => {
  it('confirms automatic approval once and allows switching it off immediately', async () => {
    rows.push(switchRow({ key: AUTO, label: 'Autonomous auto approval mode', description: 'Approve pending requests.' }));
    const section = await card();
    const choice = within(within(section).getByRole('group', { name: 'Autonomous auto approval mode' }));
    await fireEvent.click(choice.getByRole('radio', { name: 'On' }));
    await screen.findByText(AUTO_WARNING);
    expect(puts()).toEqual([{ value: 'on', confirm: false }]);
    await fireEvent.click(screen.getByRole('button', { name: 'Turn on' }));
    await screen.findByText('On. Nous will approve pending and new requests automatically.');
    await fireEvent.click(choice.getByRole('radio', { name: 'Off' }));
    await screen.findByText('Off. Requests already approved can still run.');
    expect(puts().slice(1)).toEqual([{ value: 'on', confirm: true }, { value: 'off', confirm: false }]);
  });

  it('asks the sentence first, and Cancel leaves it off', async () => {
    await card();
    await fireEvent.click(on());
    const sentence = await screen.findByText(SWITCH_SENTENCE);
    expect(puts()).toEqual([{ value: 'on', confirm: false }]);
    // On the question, not on its button: Enter pressed twice confirms nothing.
    await waitFor(() => expect(document.activeElement).toBe(sentence.parentElement));
    expect(off().checked).toBe(true);
    await fireEvent.click(screen.getByRole('button', { name: 'Cancel' }));
    expect(screen.queryByText(SWITCH_SENTENCE)).toBeNull();
    await waitFor(() => expect(document.activeElement).toBe(off()));
    expect(puts().length).toBe(1);
  });

  it('turns on only after Turn on, and says so', async () => {
    await card();
    await fireEvent.click(on());
    await screen.findByText(SWITCH_SENTENCE);
    await fireEvent.click(screen.getByRole('button', { name: 'Turn on' }));
    const note = await screen.findByText('On. Background work sends to you without asking.');
    expect(puts()).toEqual([{ value: 'on', confirm: false }, { value: 'on', confirm: true }]);
    expect(on().checked).toBe(true);
    expect(screen.queryByText(SWITCH_SENTENCE)).toBeNull();
    await waitFor(() => expect(document.activeElement).toBe(note));
    expect(screen.getByText('Changed from the dashboard, Nov 29 14:31 UTC.')).toBeTruthy();
  });

  it('turns off at once', async () => {
    rows = [switchRow({ value: 'on', source: 'owner' }), addressesRow()];
    await card();
    await fireEvent.click(off());
    await screen.findByText('Off. Sending to you asks first.');
    expect(puts()).toEqual([{ value: 'off', confirm: false }]);
    expect(off().checked).toBe(true);
  });

  it('Escape cancels the question', async () => {
    await card();
    await fireEvent.click(on());
    await fireEvent.keyDown(await screen.findByText(SWITCH_SENTENCE), { key: 'Escape' });
    expect(screen.queryByText(SWITCH_SENTENCE)).toBeNull();
    expect(puts().length).toBe(1);
  });

  it('shows a refusal as the server said it, and a 409 of another kind is not a question', async () => {
    handlers['PUT /autonomy/entries/owner_sends_mode'] = () => [409, { error: 'Not now.' }];
    await card();
    await fireEvent.click(on());
    expect((await screen.findByText('Not now.')).getAttribute('role')).toBe('alert');
    expect(screen.queryByRole('button', { name: 'Turn on' })).toBeNull();
    expect(off().checked).toBe(true);
  });
});

describe('Asking me: the check of a request', () => {
  const word = (w: string) => document.getElementById(`ent-request_checks_mode-${w}`) as HTMLInputElement;
  it.each([false, true])('turns on and off at once, with no question, and leaves the other switch (on: %s) alone', async (sends) => {
    rows = [switchRow({ value: sends ? 'on' : 'off' }), addressesRow(), checksRow()];
    await card();
    expect(screen.getByRole('group', { name: CHECKS })).toBeTruthy();
    await fireEvent.click(word('on'));
    await screen.findByText('On. A request that cannot run goes back to Nous.');
    expect(screen.queryByRole('button', { name: 'Turn on' })).toBeNull();
    expect([word('on').checked, on().checked]).toEqual([true, sends]);
    await fireEvent.click(word('off'));
    await screen.findByText('Off. A request that cannot run may reach you.');
    expect([word('off').checked, on().checked]).toEqual([true, sends]);
    expect(calls.filter((c) => c.method === 'PUT').map((c) => [c.url, c.body])).toEqual([
      ['/autonomy/entries/request_checks_mode', { value: 'on', confirm: false }],
      ['/autonomy/entries/request_checks_mode', { value: 'off', confirm: false }],
    ]);
  });

  it('is not changed by the other switch', async () => {
    rows = [switchRow(), addressesRow(), checksRow({ value: 'on', source: 'owner' })];
    await card();
    await fireEvent.click(on());
    await screen.findByText(SWITCH_SENTENCE);
    await fireEvent.click(screen.getByRole('button', { name: 'Turn on' }));
    await screen.findByText('On. Background work sends to you without asking.');
    expect([on().checked, word('on').checked]).toEqual([true, true]);
  });
});

describe('Asking me: my addresses', () => {
  const input = () => screen.getByLabelText('Add an address') as HTMLInputElement;
  async function type(text: string) {
    await fireEvent.input(input(), { target: { value: text } });
    await fireEvent.submit(input().closest('form') as HTMLFormElement); // Enter in the field
  }

  it('adds an address after a confirmation, lowercase and without spaces', async () => {
    await card();
    expect((screen.getByRole('button', { name: 'Add' }) as HTMLButtonElement).disabled).toBe(true);
    await type('  Dana@Example.com ');
    await screen.findByText(`Mail to ${DANA} without asking.`);
    await fireEvent.click(screen.getByRole('button', { name: 'Add it' }));
    await screen.findByText(`${DANA} added.`);
    expect(puts()).toEqual([{ value: [DANA], confirm: false }, { value: [DANA], confirm: true }]);
    expect(input().value).toBe('');
    expect(screen.getByRole('button', { name: `Remove ${DANA}` })).toBeTruthy();
  });

  it('keeps what was typed when the server refuses it, beside its sentence, and after Cancel', async () => {
    await card();
    await type('dana');
    await screen.findByText(/must be one email address/);
    expect(input().value).toBe('dana');
    await type(DANA);
    await screen.findByText(`Mail to ${DANA} without asking.`);
    await fireEvent.click(screen.getByRole('button', { name: 'Cancel' }));
    expect(input().value).toBe(DANA);
    await waitFor(() => expect(document.activeElement).toBe(input()));
    expect(rows[1].value).toEqual([]);
  });

  it('removes an address at once and keeps the others', async () => {
    rows = [switchRow(), addressesRow({ value: [DANA, 'dana.work@example.org'], source: 'owner' })];
    await card();
    await fireEvent.click(screen.getByRole('button', { name: `Remove ${DANA}` }));
    await screen.findByText(`${DANA} removed.`);
    expect(puts()).toEqual([{ value: ['dana.work@example.org'], confirm: false }]);
  });

  it('sends nothing for an empty field', async () => {
    await card();
    await type('   ');
    expect(puts()).toEqual([]);
  });
});

describe('Asking me: the list of changes', () => {
  it('says a change of an entry in words', () => {
    const line = (over: object) => changeLine(change({ tool: null, at: '2026-11-29T14:31:00+00:00', ...over }));
    expect(line({ key: 'owner_sends_mode', label: SWITCH, old: null, new: 'on' })).toBe(
      `${SWITCH}: Off to On, from the dashboard, Nov 29 14:31 UTC`);
    expect(line({ key: 'owner_addresses', label: 'My addresses', old: null, new: [DANA] })).toBe(
      `My addresses: none to ${DANA}, from the dashboard, Nov 29 14:31 UTC`);
    expect(line({ key: 'owner_addresses', label: 'My addresses', old: [DANA, 'a@b.co'], new: [] })).toBe(
      `My addresses: ${DANA} and a@b.co to none, from the dashboard, Nov 29 14:31 UTC`);
  });
});
