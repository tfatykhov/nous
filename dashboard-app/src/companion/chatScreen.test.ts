import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen } from '@testing-library/svelte';
import { tick } from 'svelte';
import { chat, type Message } from './chat.svelte';
import Companion from './Companion.svelte';
import { store } from './store.svelte';
import { transport } from './transport';

// F127: what the chat screen shows in each state, and what its one button does. The reading and sending themselves are
// in chat.test.ts, so the loop is not started here.

let id = 0;
function message(over: Partial<Message> = {}): Message {
  id += 1;
  return {
    id, role: 'assistant', origin: 'companion', status: 'done', reply_to: null, client_id: null, session: 's',
    at: '2026-01-05T09:00:00+00:00', activity: null, parts: [{ type: 'text', text: `text ${id}` }], ...over,
  }; // prettier-ignore
}
const running = (state = 'writing', over: Partial<Message> = {}) =>
  message({ status: 'running', activity: { state }, ...over });
const surface = (over = {}) => ({ type: 'surface', surface_id: 'nous:chat:micro_app:a', title: 'Plan', kind: 'micro_app', state: 'open', ...over });

function live(surfaceId = 'nous:chat:micro_app:a') {
  store.apply(null, {
    version: 'v1.0',
    createSurface: { surfaceId, catalogId: 'nous-core', components: [{ id: 'root', component: 'Text', text: 'the live card' }], dataModel: {}, metadata: { extensions: { com_nous_nonce: 'n' } } },
  } as never);
}

async function show(messages: Message[] = [], status: typeof chat.status = 'live') {
  chat.messages = messages;
  chat.status = status;
  const view = render(Companion);
  await tick();
  clock += 1000; // the button's word has stood long enough
  return view;
}
const button = (name: string) => screen.getByRole('button', { name });
const field = () => screen.getByLabelText('Message') as HTMLTextAreaElement;
const type = (value: string) => fireEvent.input(field(), { target: { value } });

let clock = 0;
beforeEach(async () => {
  sessionStorage.clear();
  store.reset();
  store.connection = 'live';
  Object.assign(chat, { messages: [], pending: [], status: 'live', hasOlder: false, available: true, openCards: null, starting: false });
  location.hash = '#/chat';
  await new Promise((r) => setTimeout(r, 0));
  clock = 10_000;
  vi.spyOn(performance, 'now').mockImplementation(() => clock);
  vi.spyOn(transport, 'connect').mockResolvedValue(undefined);
  vi.spyOn(transport, 'stop').mockImplementation(() => {});
  vi.spyOn(chat, 'open').mockImplementation(() => {});
  vi.spyOn(chat, 'probe').mockResolvedValue(undefined);
  vi.stubGlobal('scrollTo', () => {});
});
afterEach(() => {
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
  window.dispatchEvent(new Event('scroll')); // at the end again, so that no place is kept for the next test
  cleanup();
  location.hash = '';
});

describe('the way to the chat', () => {
  it('is shown only while the chat is switched on', async () => {
    chat.available = false;
    location.hash = '#/';
    await show();
    expect(screen.queryByRole('link', { name: 'Chat' })).toBeNull();
    chat.available = true;
    await tick();
    expect(screen.getByRole('link', { name: 'Chat' }).getAttribute('href')).toBe('#/chat');
  });

  it('counts what Nous raised beside Cards when no menu shows it', async () => {
    live('nous:heartbeat:approval_gate:x');
    await show();
    expect(screen.getByRole('link', { name: /Cards.*1 from Nous/ })).toBeTruthy();
  });

  it('is asked for again when the card stream opens, and not while the page is refused', async () => {
    store.connection = 'error';
    await show();
    const before = vi.mocked(chat.probe).mock.calls.length;
    store.connection = 'live';
    await tick();
    expect(vi.mocked(chat.probe).mock.calls.length).toBe(before + 1);
    store.connection = 'refused';
    await tick();
    document.dispatchEvent(new Event('visibilitychange'));
    expect(vi.mocked(chat.probe).mock.calls.length).toBe(before + 1);
  });

  it('asks whether the chat is on again when the page is looked at', async () => {
    await show();
    const before = vi.mocked(chat.probe).mock.calls.length;
    document.dispatchEvent(new Event('visibilitychange'));
    expect(vi.mocked(chat.probe).mock.calls.length).toBe(before + 1);
  });
});

describe('what the screen says', () => {
  it.each([
    ['off', 'The chat is switched off.'],
    ['missing', 'The chat is switched off.'],
    ['signin', 'Sign in again to chat.'],
    ['loading', 'Loading the chat.'],
    ['live', 'No messages yet. What you write here and in Telegram is one conversation.'],
    ['offline', 'No connection. Trying again.'],
  ] as const)('%s', async (status, words) => {
    const { container } = await show([], status);
    expect(container.textContent).toContain(words);
    expect(screen.queryByLabelText('Message') === null).toBe(['off', 'missing', 'signin'].includes(status));
  });

  it.each([
    [running('waiting'), 'Waiting its turn'],
    [running('thinking'), 'Thinking'],
    [running('tool'), 'Using a tool'],
    [running('writing'), 'Writing'],
    [running('something new'), 'Working'],
    [running('constructor'), 'Working'],
    [message({ status: 'stopped' }), 'Stopped'],
    [message({ status: 'failed' }), 'Failed'],
    [message({ status: 'interrupted' }), 'Cut off'],
    [message({ origin: 'telegram' }), 'Telegram'],
    [message({ role: 'new', parts: [] }), 'New chat'],
    [message({ parts: [{ type: 'chart' }] }), 'This part cannot be shown here.'],
    [message({ role: 'result' }), 'text'],
  ])('a message (%#)', async (m, words) => {
    const { container } = await show([m]);
    expect(container.querySelector('.list')?.textContent).toContain(words);
  });

  it('says that a message waits for the one above that did not get through', async () => {
    chat.pending = [
      { clientId: 'a', text: 'first', state: 'failed', final: false, error: '' },
      { clientId: 'b', text: 'second', state: 'sending', final: false, error: '' },
    ];
    const { container } = await show();
    const [first, second] = container.querySelectorAll('.mine');
    expect(first.textContent).toContain('Not sent');
    expect(second.textContent).toContain('Waits for the message above');
  });

  it('keeps the place on the page when older messages come in above', async () => {
    chat.hasOlder = true;
    await show([message()]);
    const heights = [1000, 1600];
    vi.spyOn(document.documentElement, 'scrollHeight', 'get').mockImplementation(() => heights[0]);
    vi.spyOn(chat, 'loadOlder').mockImplementation(async () => void heights.shift());
    const moved = vi.fn();
    vi.stubGlobal('scrollBy', moved);
    await fireEvent.click(button('Show older messages'));
    await vi.waitFor(() => expect(moved).toHaveBeenCalledWith(0, 600));
  });

  it('follows a growing reply until the reader moves up, and again after a message of their own', async () => {
    let height = 1000;
    let top = 0;
    let grown = () => {};
    vi.stubGlobal('innerHeight', 600);
    vi.stubGlobal('ResizeObserver', class { constructor(cb: () => void) { grown = cb; } observe() {} disconnect() {} }); // prettier-ignore
    vi.spyOn(document.documentElement, 'scrollHeight', 'get').mockImplementation(() => height);
    vi.spyOn(window, 'scrollY', 'get').mockImplementation(() => top);
    const scroll = (to: number) => ((top = to), window.dispatchEvent(new Event('scroll')));
    vi.stubGlobal('scrollTo', (_x: number, y: number) => (top = Math.min(y, height - 600)));
    vi.spyOn(chat, 'send').mockImplementation(() => {});
    await show([running()]);
    grown();
    expect(top).toBe(400);
    expect(document.documentElement.style.overflowAnchor).toBe('none'); // the browser does not move the page as well
    height = 3000; // it grew before the browser told of the last movement
    scroll(400);
    grown();
    expect(top).toBe(2400);
    vi.stubGlobal('innerHeight', 300); // the keyboard opens
    top = 2100;
    window.dispatchEvent(new Event('resize'));
    expect(top).toBe(2400);
    vi.stubGlobal('innerHeight', 600);
    scroll(1500);
    await tick();
    expect(document.documentElement.style.overflowAnchor).toBe('');
    height = 3500;
    grown();
    expect(top).toBe(1500);
    scroll(2900); // back at the end, then up again: that is the reader too
    scroll(2000);
    height = 4000;
    grown();
    expect(top).toBe(2000);
    await type('and this');
    clock += 500;
    await fireEvent.click(button('Send'));
    await tick();
    expect(top).toBe(3400);
  });

  it('stays with the older messages in a list shorter than the window, and leaves nothing behind', async () => {
    let grown = () => {};
    vi.stubGlobal('ResizeObserver', class { constructor(cb: () => void) { grown = cb; } observe() {} disconnect() {} }); // prettier-ignore
    const to = vi.fn();
    vi.stubGlobal('scrollTo', to);
    vi.spyOn(chat, 'loadOlder').mockResolvedValue();
    chat.hasOlder = true;
    await show([message()]);
    expect(document.documentElement.style.overflowAnchor).toBe('none');
    to.mockClear();
    await fireEvent.click(button('Show older messages'));
    grown();
    expect(to).not.toHaveBeenCalled();
    cleanup();
    expect(document.documentElement.style.overflowAnchor).toBe('');
  });

  it('is where the reader left it after a look at the cards', async () => {
    let top = 0;
    vi.stubGlobal('innerHeight', 600);
    vi.spyOn(document.documentElement, 'scrollHeight', 'get').mockImplementation(() => 5000);
    vi.spyOn(window, 'scrollY', 'get').mockImplementation(() => top);
    const to = vi.fn();
    vi.stubGlobal('scrollTo', to);
    await show([message()]);
    for (const y of [3000, 700]) {
      top = y;
      window.dispatchEvent(new Event('scroll'));
    }
    top = 0; // the browser is at the top as soon as the list is gone
    cleanup();
    await show([message()]);
    await tick();
    expect(to).toHaveBeenLastCalledWith(0, 700);
  });

  it('looks again whether the chat is on', async () => {
    await show([], 'off');
    const before = vi.mocked(chat.open).mock.calls.length;
    await fireEvent.click(button('Check again'));
    expect(vi.mocked(chat.open).mock.calls.length).toBe(before + 1);
  });

  it("shows the owner's text as typed and a reply as Markdown", async () => {
    const { container } = await show([
      message({ role: 'user', parts: [{ type: 'text', text: 'del *.log and *.txt' }] }),
      message({ parts: [{ type: 'text', text: 'a **bold** word' }] }),
    ]);
    expect(container.querySelector('.mine')?.textContent).toContain('del *.log and *.txt');
    expect(container.querySelector('.reply strong')?.textContent).toBe('bold');
  });

  it('draws a card live only in the newest message that shows it', async () => {
    live();
    const { container } = await show([message({ parts: [surface()] }), message({ parts: [surface()] })]);
    const [first, second] = container.querySelectorAll('.reply');
    expect(first.textContent).toContain('Shown again further down.');
    expect(second.textContent).toContain('the live card');
    expect(container.querySelectorAll('.reply .surface')).toHaveLength(1);
  });

  it('draws a card that arrives after its message, and closes it when it goes', async () => {
    const { container } = await show([message({ parts: [surface()] }), message({ parts: [surface({ surface_id: 'constructor' })] })]);
    expect(container.querySelectorAll('.gone')).toHaveLength(2);
    live();
    await tick();
    expect(container.querySelector('.reply')?.textContent).toContain('the live card');
    expect(container.querySelectorAll('.gone')).toHaveLength(1); // no card is called "constructor"
    store.apply(null, { version: 'v1.0', deleteSurface: { surfaceId: 'nous:chat:micro_app:a' } } as never);
    chat.openCards = new Set(['another']);
    await tick();
    expect(container.querySelector('.reply')?.textContent).toContain('This is no longer available.');
  });

  it('closes a card by the answer of the chat while the card stream is away and still holds it', async () => {
    live();
    const { container } = await show([message({ parts: [surface()] })]);
    chat.openCards = new Set(['nous:chat:micro_app:a']);
    await tick();
    expect(container.querySelector('.reply')?.textContent).toContain('the live card');
    chat.openCards = new Set();
    await tick();
    expect(container.querySelector('.reply')?.textContent).not.toContain('the live card');
    expect(container.querySelector('.reply')?.textContent).toContain('This is no longer available.');
  });

  it('shows why a card is closed, and that one is still on its way', async () => {
    const gone = message({ parts: [surface({ state: 'closed', message: 'This was answered or closed.' })] });
    const missing = message({ parts: [surface({ surface_id: 'nous:chat:micro_app:b' })] });
    const { container } = await show([gone, missing]);
    expect(container.textContent).toContain('This was answered or closed.');
    expect(container.textContent).toContain('Loading this card.');
  });

  it('keeps a message that was not sent, to send again or remove', async () => {
    chat.pending = [
      { clientId: 'a', text: 'hello', state: 'failed', final: false, error: 'No answer. Send it again.' },
      { clientId: 'b', text: '/start', state: 'failed', final: true, error: 'This command works in Telegram only.' },
    ];
    const { container } = await show();
    expect(container.textContent).toContain('Not sent. No answer. Send it again.');
    expect(screen.getAllByRole('button', { name: 'Send again' })).toHaveLength(1);
    expect(screen.getAllByRole('button', { name: 'Remove' })).toHaveLength(2);
    expect(screen.getByRole('status').textContent).toBe('Message not sent');
    await fireEvent.click(screen.getAllByRole('button', { name: 'Remove' })[0]);
    await tick();
    expect(chat.pending.map((p) => p.clientId)).toEqual(['b']);
    expect(document.activeElement).toBe(field());
  });
});

describe('the button', () => {
  it('sends what is typed, empties the field and keeps no draft', async () => {
    const send = vi.spyOn(chat, 'send').mockImplementation(() => {});
    await show();
    await type('hello');
    expect(sessionStorage.getItem('nous.chat.draft')).toBe('hello');
    await fireEvent.click(button('Send'));
    expect(send).toHaveBeenCalledWith('hello');
    expect(field().value).toBe('');
    expect(sessionStorage.getItem('nous.chat.draft')).toBeNull();
  });

  it('stops the reply being made, not the one that waits', async () => {
    const stop = vi.spyOn(chat, 'stop').mockResolvedValue(true);
    const now = running();
    await show([running('waiting', { id: 1 }), now, running('waiting', { id: 9000 })]);
    await fireEvent.click(button('Stop'));
    expect(stop).toHaveBeenCalledExactlyOnceWith(now.id);
  });

  it('is Send while something is typed, and for a reply that is written in Telegram', async () => {
    const view = await show([running()]);
    await type('more');
    expect(button('Send')).toBeTruthy();
    view.unmount();
    const { container } = await show([running('writing', { origin: 'telegram' })]);
    expect(button('Send').getAttribute('aria-disabled')).toBe('false'); // the draft is still there
    expect(container.textContent).toContain('This reply is for Telegram. It cannot be stopped here.');
  });

  it('ignores a tap within half a second after its word changed, and one that began on the other word', async () => {
    const stop = vi.spyOn(chat, 'stop').mockResolvedValue(true);
    await show([]);
    await fireEvent.pointerDown(button('Send'));
    chat.messages = [running()];
    await tick();
    clock += 1000;
    await fireEvent.click(button('Stop')); // the finger went down on Send
    expect(stop).not.toHaveBeenCalled();
    chat.messages = [];
    await tick();
    chat.messages = [running()];
    await tick();
    clock += 400;
    await fireEvent.click(button('Stop')); // too soon
    expect(stop).not.toHaveBeenCalled();
    clock += 200;
    await fireEvent.click(button('Stop'));
    expect(stop).toHaveBeenCalledOnce();
  });

  it('says that a Stop did not work', async () => {
    vi.spyOn(chat, 'stop').mockResolvedValue(false);
    const { container } = await show([running()]);
    await fireEvent.click(button('Stop'));
    await tick();
    expect(container.textContent).toContain('Could not stop the reply. Try again.');
  });

  it('sends nothing while four replies are open or the text is too long, and keeps the text', async () => {
    const send = vi.spyOn(chat, 'send').mockImplementation(() => {});
    const { container } = await show([running('waiting'), running('waiting'), running('waiting'), running()]);
    await type('a fifth');
    await fireEvent.click(button('Send'));
    expect(container.textContent).toContain('Four replies are waiting. Send when one has ended.');
    chat.messages = [];
    await type('\u{1F600}'.repeat(31_990));
    expect(container.textContent).toContain('10 characters left');
    await type('a'.repeat(32_001));
    await fireEvent.click(button('Send'));
    expect(container.textContent).toContain('1 character too many.');
    expect(send).not.toHaveBeenCalled();
    expect(field().value).toHaveLength(32_001);
  });
});

describe('New chat', () => {
  it('cannot be pressed while one is being asked for or a message is being sent, but behind one that failed', async () => {
    await show([message()]);
    const start = vi.spyOn(chat, 'startNew').mockResolvedValue(true);
    const off = () => button('New chat').getAttribute('aria-disabled');
    expect(off()).toBe('false');
    chat.starting = true;
    await tick();
    expect(off()).toBe('true');
    await fireEvent.click(button('New chat'));
    expect(start).not.toHaveBeenCalled();
    chat.starting = false;
    chat.pending = [{ clientId: 'a', text: 'x', state: 'sending', final: false, error: '' }];
    await tick();
    expect(off()).toBe('true');
    chat.pending = [{ clientId: 'a', text: 'x', state: 'failed', final: false, error: '' }, { clientId: 'b', text: 'y', state: 'sending', final: false, error: '' }];
    await tick();
    expect(off()).toBe('false');
    await fireEvent.click(button('New chat'));
    expect(start).toHaveBeenCalledTimes(1);
  });
});

describe('a screen reader', () => {
  const said = () => screen.getByRole('status').textContent;

  it('hears what stands beside the button, and hears it again the next time', async () => {
    vi.spyOn(chat, 'startNew').mockResolvedValue(false);
    await show([message()]);
    chat.status = 'offline';
    await tick();
    expect(said()).toBe('No connection. Trying again.');
    chat.status = 'live';
    await tick();
    expect(said()).toBe('');
    await fireEvent.click(button('New chat'));
    await vi.waitFor(() => expect(said()).toBe('Could not start a new chat. Try again.'));
  });

  it('hears the end of one reply and the start of the next', async () => {
    await show([running('writing', { id: 1 })]);
    chat.messages = [message({ id: 1 }), running('thinking', { id: 2 })];
    await tick();
    expect(said()).toBe('Reply finished. Nous is replying');
    chat.messages = [running('writing', { id: 0 }), ...chat.messages]; // an older one comes in: none has ended
    await tick();
    expect(said()).toBe('Nous is replying');
  });

  it('hears once that a message is too long, not every step of the count', async () => {
    await show();
    await type('a'.repeat(31_000));
    expect(said()).toBe('');
    await type('a'.repeat(32_001));
    expect(said()).toBe('The message is too long.');
  });

  it('keeps its place when the pressed button goes', async () => {
    vi.spyOn(chat, 'retry').mockImplementation(() => void (chat.pending = []));
    chat.pending = [{ clientId: 'a', text: 'hello', state: 'failed', final: false, error: '' }];
    await show();
    const again = button('Send again');
    again.focus();
    await fireEvent.click(again, { detail: 1 }); // by finger or mouse: no keyboard opens
    await tick();
    expect(document.activeElement).not.toBe(field());
    chat.pending = [{ clientId: 'a', text: 'hello', state: 'failed', final: false, error: '' }];
    await tick();
    await fireEvent.click(button('Send again'));
    await tick();
    expect(document.activeElement).toBe(field());
  });

  it('gets each message in its own direction', async () => {
    const { container } = await show([message({ role: 'user', parts: [{ type: 'text', text: 'שלום' }] }), message({ id: 2 })]);
    expect(container.querySelector('.bubble')!.getAttribute('dir')).toBe('auto');
    expect(container.querySelector('.reply p')!.getAttribute('dir')).toBe('auto');
  });
});

describe('the keyboard', () => {
  const enter = (over = {}) => fireEvent.keyDown(field(), { key: 'Enter', ...over });

  it('Enter sends; with Shift, while composing, and on a touch screen it does not', async () => {
    const send = vi.spyOn(chat, 'send').mockImplementation(() => {});
    await show();
    await type('hello');
    await enter({ shiftKey: true });
    await enter({ isComposing: true });
    vi.stubGlobal('matchMedia', () => ({ matches: true }));
    await enter();
    expect(send).not.toHaveBeenCalled();
    await enter({ ctrlKey: true });
    expect(send).toHaveBeenCalledOnce();
  });

  it('Enter on an empty field never stops a reply', async () => {
    const stop = vi.spyOn(chat, 'stop').mockResolvedValue(true);
    await show([running()]);
    await enter();
    expect(stop).not.toHaveBeenCalled();
  });
});

describe('a screen reader', () => {
  it('hears when a reply begins and how it ended, once', async () => {
    const m = running();
    await show([m]);
    const said = screen.getByRole('status');
    expect(said.textContent).toBe('Nous is replying');
    chat.messages = [{ ...m, status: 'stopped', activity: null }];
    await tick();
    expect(said.textContent).toBe('Reply stopped');
  });
});
