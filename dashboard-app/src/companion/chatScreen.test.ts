import { readFileSync } from 'node:fs';
import { join } from 'node:path';
import { fileInfo, type FilePart } from './ChatFile.svelte';
import { axis, sentence, numbers, type Chart } from './chartData';
import Text from './catalog/Text.svelte';
import { parseMarkdown, type TableBlock } from './markdown';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen } from '@testing-library/svelte';
import { tick } from 'svelte';
import { chat, type Message, type Part } from './talk.svelte';
import Companion from './Companion.svelte';
import { store } from './store.svelte';
import { transport } from './transport';

// F127: what the chat screen shows in each state, and what its one button does. The reading and sending themselves are
// in talk.test.ts, so the loop is not started here.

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
// jsdom has dialog markup but no top layer.
HTMLDialogElement.prototype.showModal ??= function () { this.open = true; };

beforeEach(async () => {
  sessionStorage.clear();
  localStorage.clear();
  store.reset();
  store.connection = 'live';
  Object.assign(chat, { messages: [], previous: [], pending: [], unread: 0, updateGroup: undefined, about: null, status: 'live', hasOlder: false, available: true, openCards: null, starting: false });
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
  cleanup();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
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

  it('says offline in every width', async () => {
    vi.stubGlobal('innerWidth', 390);
    store.connection = 'error';
    live('nous:heartbeat:approval_gate:a');
    live('nous:heartbeat:approval_gate:b');
    await show();
    expect(button('Menu, 2 from Nous')).toBeTruthy();
    expect(screen.getByText('offline')).toBeTruthy();
    vi.stubGlobal('innerWidth', 1300);
    await fireEvent.resize(window);
    expect(screen.getByText('offline')).toBeTruthy();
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

describe('the way to the chat, while it has never answered', () => {
  afterEach(() => void vi.useRealTimers());

  it('is asked for again by itself, but not while the page is refused or gone', async () => {
    vi.useFakeTimers({ toFake: ['setInterval', 'clearInterval'] });
    const view = await show();
    const asked = () => vi.mocked(chat.probe).mock.calls.length;
    const before = asked();
    vi.advanceTimersByTime(60_000);
    expect(asked()).toBe(before + 2);
    store.connection = 'refused';
    vi.advanceTimersByTime(60_000);
    expect(asked()).toBe(before + 2);
    store.connection = 'error';
    await tick();
    view.unmount();
    vi.advanceTimersByTime(60_000);
    expect(asked()).toBe(before + 2);
  });
});

describe('the question at the start whether the chat is on', () => {
  const page = { rev: 'r', messages: [], reset: false, more: false };
  it.each<[string, string, () => Response, string[]]>([
    ['the cards, chat on', '#/', () => Response.json(page), ['limit=1', 'first page']],
    ['the cards, chat off', '#/', () => Response.json({ error: { code: 'CHAT_OFF' } }, { status: 404 }), ['limit=1']],
    ['the chat itself', '#/chat', () => Response.json(page), ['first page']],
    ['no connection at first', '#/', () => Response.json({}, { status: 503 }), ['limit=1', 'limit=1']],
  ])('is asked once: %s', async (_, hash, answer, expected) => {
    vi.mocked(chat.open).mockRestore();
    vi.mocked(chat.probe).mockRestore();
    const asked: string[] = [];
    vi.stubGlobal('fetch', async (path: string) => {
      if (path === '/conversation/voice') return Response.json({ provider: 'device' });
      const query = new URL(path, 'http://x').searchParams;
      if (query.has('after')) return new Promise(() => {}); // the read that waits for news
      asked.push(query.has('limit') ? 'limit=1' : 'first page');
      return answer();
    });
    chat.close();
    Object.assign(chat, { available: false, answered: false, seen: null });
    location.hash = hash;
    await new Promise((r) => setTimeout(r, 0));
    store.connection = 'connecting';
    render(Companion);
    store.connection = 'live'; // the cards are there before the chat has answered
    await new Promise((r) => setTimeout(r, 20));
    if (expected[1] === 'limit=1') expect(asked).toEqual(['limit=1']);
    store.connection = 'resyncing';
    await tick();
    store.connection = 'live';
    await new Promise((r) => setTimeout(r, 20));
    chat.close();
    expect(asked).toEqual(expected);
  });
});

describe('what the screen says', () => {
  it.each([
    ['off', 'The chat is switched off.'],
    ['signin', 'Sign in again to chat.'],
    ['loading', 'Loading the chat.'],
    ['live', 'No messages yet. What you write here and in Telegram is one conversation.'],
    ['offline', 'Offline. Trying again.'],
  ] as const)('%s', async (status, words) => {
    const { container } = await show([], status);
    expect(container.textContent).toContain(words);
    expect(screen.queryByLabelText('Message') === null).toBe(['off', 'signin'].includes(status));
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
    [message({ parts: [{ type: 'chart' }] }), 'This part cannot be shown here.'],
    [message({ role: 'result' }), 'text'],
  ])('a message (%#)', async (m, words) => {
    const { container } = await show([m]);
    expect(container.querySelector('.list')?.textContent).toContain(words);
  });

  it('says that a message waits for the one above that did not get through', async () => {
    chat.pending = [
      { clientId: 'a', text: 'first', at: 0, state: 'failed', final: false, error: '' },
      { clientId: 'b', text: 'second', at: 0, state: 'sending', final: false, error: '' },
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
    heights[0] = innerHeight; // leave the saved reading position at the end
    window.dispatchEvent(new Event('scroll'));
  });

  it('stays with the older messages in a list shorter than the window, and at the end when none came', async () => {
    let height = 500;
    let grown = () => {};
    vi.stubGlobal('innerHeight', 600);
    vi.stubGlobal('ResizeObserver', class { constructor(cb: () => void) { grown = cb; } observe() {} disconnect() {} }); // prettier-ignore
    vi.spyOn(document.documentElement, 'scrollHeight', 'get').mockImplementation(() => height);
    vi.stubGlobal('scrollBy', () => {});
    const to = vi.fn();
    vi.stubGlobal('scrollTo', to);
    chat.hasOlder = true;
    const load = vi.spyOn(chat, 'loadOlder').mockResolvedValue(undefined);
    await show([message()]);
    window.dispatchEvent(new Event('scroll')); // at the end, wherever the test before this one left the page
    const older = async () => {
      await fireEvent.click(button('Show older messages'));
      await new Promise((r) => setTimeout(r, 0));
      to.mockClear();
      grown();
      return to.mock.calls.length;
    };
    expect(await older()).toBe(1);
    load.mockImplementation(async () => {
      height = 2000;
      grown(); // the browser tells of the growth before the place is held
      expect(to).not.toHaveBeenCalled();
    });
    to.mockClear();
    expect(await older()).toBe(0);
    height = innerHeight;
    window.dispatchEvent(new Event('scroll'));
  });

  it('comes back to the place where the reader was after a look at the cards', async () => {
    let top = 0;
    vi.stubGlobal('innerHeight', 600);
    vi.spyOn(document.documentElement, 'scrollHeight', 'get').mockImplementation(() => 5000);
    vi.spyOn(window, 'scrollY', 'get').mockImplementation(() => top);
    const to = vi.fn();
    vi.stubGlobal('scrollTo', to);
    const scroll = (y: number) => ((top = y), window.dispatchEvent(new Event('scroll')));
    await show([message()]);
    scroll(3000);
    scroll(700);
    top = 0; // the browser moves up as soon as the list is gone
    cleanup();
    await show([message()]);
    await tick();
    expect(to).toHaveBeenLastCalledWith(0, 700);
    scroll(4400); // at the end again: the next test starts there
  });

  it('follows a growing reply until the reader moves up, and again after a message of their own', async () => {
    let height = 1000;
    let top = 0;
    let grown = () => {};
    const observe = vi.fn();
    vi.stubGlobal('innerHeight', 600);
    vi.stubGlobal('ResizeObserver', class { constructor(cb: () => void) { grown = cb; } observe = observe; disconnect() {} }); // prettier-ignore
    vi.spyOn(document.documentElement, 'scrollHeight', 'get').mockImplementation(() => height);
    vi.spyOn(window, 'scrollY', 'get').mockImplementation(() => top);
    const scroll = (to: number) => ((top = to), window.dispatchEvent(new Event('scroll')));
    vi.stubGlobal('scrollTo', (_x: number, y: number) => (top = Math.min(y, height - 600)));
    vi.spyOn(chat, 'send').mockImplementation(() => {});
    await show([running()]);
    expect(observe).toHaveBeenCalledWith(document.body); // also what stands above the chat, as the install notice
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

  it('sends no press on a card just after the chat followed new text, but does after a scroll by hand', async () => {
    let grown = () => {};
    let height = 2000;
    let top = 1400;
    vi.stubGlobal('ResizeObserver', class { constructor(cb: () => void) { grown = cb; } observe() {} disconnect() {} }); // prettier-ignore
    vi.spyOn(document.documentElement, 'scrollHeight', 'get').mockImplementation(() => height);
    vi.spyOn(window, 'scrollY', 'get').mockImplementation(() => top);
    vi.stubGlobal('innerHeight', 600);
    vi.stubGlobal('scrollTo', (_x: number, y: number) => (top = Math.min(y, height - 600)));
    const post = vi.spyOn(transport, 'postAction').mockResolvedValue({ ok: true, message: '' });
    store.apply(null, {
      version: 'v1.0',
      createSurface: {
        surfaceId: 'nous:chat:micro_app:a', catalogId: 'nous-core', dataModel: {}, metadata: { extensions: { com_nous_nonce: 'n' } },
        components: [{ id: 'root', component: 'Button', child: 'l', action: { event: { name: 'go' } } }, { id: 'l', component: 'Text', text: 'Go' }],
      },
    } as never); // prettier-ignore
    await show([message({ parts: [surface()] }), running()]);

    grown(); // nothing moved: the page is at its end already
    await fireEvent.click(button('Go'));
    expect(post).toHaveBeenCalledTimes(1);

    height = 2100;
    grown();
    expect(top).toBe(1500);
    await fireEvent.click(button('Go'));
    expect(post).toHaveBeenCalledTimes(1);
    expect(screen.getByRole('alert').textContent).toBe('The page just changed. Check it and press again.');
    clock += 500;
    await fireEvent.click(button('Go'));
    expect(post).toHaveBeenCalledTimes(2);

    top = 1000;
    await fireEvent.scroll(window);
    height = 2200;
    grown(); // the reader has moved up: the chat does not follow
    await fireEvent.click(button('Go'));
    expect(post).toHaveBeenCalledTimes(3);
    top = 1600; // at the end again: the next test starts there
    await fireEvent.scroll(window);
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
    await tick();
    expect(container.querySelector('.reply')?.textContent).not.toContain('the live card');
  });

  it('draws no card that the chat names as closed, also when the card stream still holds it', async () => {
    live();
    store.connection = 'error';
    const { container } = await show([message({ parts: [surface()] })]);
    chat.openCards = new Set(['nous:chat:micro_app:a']);
    await tick();
    expect(container.querySelector('.reply')?.textContent).toContain('the live card');
    chat.openCards = new Set();
    await tick();
    expect(container.querySelector('.reply')?.textContent).not.toContain('the live card');
    expect(container.querySelector('.reply')?.textContent).toContain('This is no longer available.');
  });

  it('shows why a card is closed, and that one is still on its way or cannot be shown', async () => {
    const gone = message({ parts: [surface({ state: 'closed', message: 'This was answered or closed.' })] });
    const missing = message({ parts: [surface({ surface_id: 'nous:chat:micro_app:b' })] });
    store.connection = 'connecting';
    const { container } = await show([gone, missing]);
    expect(container.textContent).toContain('This was answered or closed.');
    expect(container.textContent).toContain('Loading this card.');
    store.connection = 'live'; // the message can be here a moment before its card
    await tick();
    expect(container.textContent).toContain('Loading this card.');
    for (const [skipped, connection] of [[1, 'live'], [0, 'error']] as const) {
      Object.assign(store, { skipped, connection });
      await tick();
      expect(container.textContent).not.toContain('Loading this card.');
      expect(container.textContent).toContain('This card cannot be shown right now.');
    }
  });

  it('attributes an interrupted page question without offering to resend it as owner text', async () => {
    const question = message({ role: 'user', client_id: 'next:page:tap',
      parts: [{ type: 'text', text: 'What remains?', page: { surface: 's', title: 'Greenhouse' } }] });
    const { container } = await show([question, message({ status: 'interrupted', reply_to: question.id })]);
    expect(container.textContent).toContain('From the page “Greenhouse”');
    expect(screen.queryByRole('button', { name: 'Send again' })).toBeNull();
  });

  it('keeps a message that was not sent, to send again or remove', async () => {
    chat.pending = [
      { clientId: 'a', text: 'hello', at: 0, state: 'failed', final: false, error: 'No answer. Send it again.' },
      { clientId: 'b', text: '/start', at: 0, state: 'failed', final: true, error: 'This command works in Telegram only.' },
    ];
    const { container } = await show();
    expect(container.textContent).toContain('Not sent. No answer. Send it again.');
    expect(screen.getAllByRole('button', { name: 'Send again' })).toHaveLength(1);
    expect(screen.getAllByRole('button', { name: 'Remove' })).toHaveLength(2);
    expect(screen.getByRole('status').textContent).toBe('Message not sent');
    await fireEvent.click(screen.getAllByRole('button', { name: 'Remove' })[0]);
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

  it('stops the newer of two replies that are written side by side after New chat', async () => {
    const stop = vi.spyOn(chat, 'stop').mockResolvedValue(true);
    const [older, newer] = [running(), running()];
    await show([older, newer]);
    await fireEvent.click(button('Stop'));
    expect(stop).toHaveBeenCalledExactlyOnceWith(newer.id);
  });

  it('does not stop the reply that took the place of the one the finger was on', async () => {
    const stop = vi.spyOn(chat, 'stop').mockResolvedValue(true);
    const [a, b] = [running(), running('waiting')];
    await show([a, b]);
    await fireEvent.pointerDown(button('Stop'));
    await fireEvent.click(button('Stop'));
    expect(stop.mock.calls).toEqual([[a.id]]);
    await fireEvent.pointerDown(button('Stop')); // the second press begins on A
    chat.messages = [{ ...a, status: 'stopped', activity: null }, { ...b, activity: { state: 'writing' } }];
    await tick();
    clock += 1000;
    await fireEvent.click(button('Stop'));
    expect(stop).toHaveBeenCalledTimes(1);
    chat.messages = [running()];
    await tick();
    clock += 400;
    await fireEvent.pointerDown(button('Stop'));
    await fireEvent.click(button('Stop')); // on the new one, but too soon
    expect(stop).toHaveBeenCalledTimes(1);
  });

  it('has a Stop beside Send while there is a draft, with the same guard', async () => {
    const stop = vi.spyOn(chat, 'stop').mockResolvedValue(true);
    const send = vi.spyOn(chat, 'send').mockImplementation(() => {});
    const m = running();
    await show([m]);
    await type('more');
    await fireEvent.click(button('Stop')); // it came up under the finger
    expect(stop).not.toHaveBeenCalled();
    clock += 500;
    const next = running();
    await fireEvent.pointerDown(button('Stop'));
    chat.messages = [next];
    await tick();
    clock += 500;
    await fireEvent.click(button('Stop')); // it went down on the reply before
    expect(stop).not.toHaveBeenCalled();
    button('Stop').focus();
    await fireEvent.click(button('Stop'));
    expect(stop).toHaveBeenCalledExactlyOnceWith(next.id);
    await tick();
    expect(document.activeElement).toBe(field()); // the button may go
    chat.messages = []; // the reply ends: Send is still Send, and a tap on it counts at once
    await tick();
    expect(screen.queryByRole('button', { name: 'Stop' })).toBeNull();
    await fireEvent.click(button('Send'));
    expect(send).toHaveBeenCalledExactlyOnceWith('more');
  });

  it('is Send while something is typed, and for a reply that is written in Telegram', async () => {
    const view = await show([running()]);
    await type('more');
    expect(button('Send')).toBeTruthy();
    view.unmount();
    const { container } = await show([running('writing', { origin: 'telegram' })]);
    expect(button('Send').getAttribute('aria-disabled')).toBe('false'); // the draft is still there
    expect(screen.queryByRole('button', { name: 'Stop' })).toBeNull();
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

  it('says no longer that a Stop did not work once the reply has ended or something is typed', async () => {
    vi.spyOn(chat, 'stop').mockResolvedValue(false);
    const { container } = await show([running()]);
    const failed = async () => {
      await fireEvent.click(button('Stop'));
      await vi.waitFor(() => expect(container.querySelector('.line')?.textContent).toContain('Could not stop'));
    };
    await failed();
    await type('x'.repeat(32001));
    expect(container.querySelector('.line')?.textContent).toBe('1 character too many.');
    await type('');
    clock += 1000;
    await failed();
    chat.messages = [message()];
    chat.status = 'offline';
    await tick();
    expect(container.querySelector('.line')?.textContent).toBe('Offline. Trying again.');
  });

  it('takes a key press after a press that ended without a click, and keeps the guard for a finger', async () => {
    const send = vi.spyOn(chat, 'send').mockImplementation(() => {});
    vi.spyOn(chat, 'stop').mockResolvedValue(true);
    await show([running()]);
    const other = async (event: () => Promise<unknown>) => {
      await type('');
      clock += 1000;
      await fireEvent.pointerDown(button('Stop'));
      await event();
      await type('hello'); // the filled button is Send now
      clock += 1000;
      await fireEvent.click(button('Send'));
      return send.mock.calls.length;
    };
    const leave = (pointerType: string) => () => {
      const e = Object.assign(new Event('pointerleave'), { pointerType });
      return Promise.resolve(button('Stop').dispatchEvent(e));
    };
    expect(await other(leave('touch'))).toBe(0); // that is what comes before a finger's click
    expect(await other(leave('mouse'))).toBe(1);
    expect(await other(() => fireEvent.pointerCancel(button('Stop')))).toBe(2);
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
    chat.pending = [{ clientId: 'a', text: 'x', at: 0, state: 'sending', final: false, error: '' }];
    await tick();
    expect(off()).toBe('true');
    chat.pending = [{ clientId: 'a', text: 'x', at: 0, state: 'failed', final: false, error: '' }, { clientId: 'b', text: 'y', at: 0, state: 'sending', final: false, error: '' }];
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
    expect(said()).toBe('Offline. Trying again.');
    chat.status = 'live';
    await tick();
    expect(said()).toBe('');
    await fireEvent.click(button('New chat'));
    await vi.waitFor(() => expect(said()).toBe('Could not start a new chat. Try again.'));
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
    chat.pending = [{ clientId: 'a', text: 'hello', at: 0, state: 'failed', final: false, error: '' }];
    await show();
    const again = button('Send again');
    again.focus();
    await fireEvent.click(again, { detail: 1 }); // by finger or mouse: no keyboard opens
    await tick();
    expect(document.activeElement).not.toBe(field());
    chat.pending = [{ clientId: 'a', text: 'hello', at: 0, state: 'failed', final: false, error: '' }];
    await tick();
    await fireEvent.click(button('Send again'));
    await tick();
    expect(document.activeElement).toBe(field());
  });

  it('keeps its place after Remove by key or mouse; a finger does not get the keyboard', async () => {
    for (const [detail, pointerType, there] of [[1, 'touch', false], [1, 'mouse', true], [0, '', true]] as const) {
      chat.pending = [{ clientId: 'a', text: 'hello', at: 0, state: 'failed', final: false, error: '' }];
      await show();
      button('Remove').dispatchEvent(Object.assign(new MouseEvent('click', { bubbles: true, detail }), { pointerType }));
      await tick();
      expect(chat.pending).toEqual([]);
      expect(document.activeElement === field()).toBe(there);
      cleanup();
    }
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
  it('hears that a reply failed also when the next one starts in the same read, each time', async () => {
    const [a, b, c] = [running(), running('waiting'), running('waiting')];
    await show([a, b, c]);
    const said = () => screen.getByRole('status').textContent!;
    const failed = (m: Message) => ({ ...m, status: 'failed', activity: null });
    const now = (m: Message) => ({ ...m, activity: { state: 'thinking' } });
    chat.messages = [failed(a), now(b), c];
    await tick();
    const first = said();
    expect(first).toBe('Reply failed. Nous is replying');
    chat.messages = [failed(a), failed(b), now(c)];
    await tick();
    expect(said().trim()).toBe(first);
    expect(said()).not.toBe(first); // the same text again would not be read out
  });

  it('goes on at the button there when the field goes, and hears that the chat was switched off', async () => {
    await show([message()]);
    field().focus();
    chat.status = 'signin';
    await tick();
    expect(document.activeElement).toBe(button('Sign in'));
    chat.status = 'off';
    await tick();
    expect(document.activeElement).toBe(button('Check again'));
    expect(screen.getByRole('status').textContent).toBe('The chat is switched off.');
    chat.status = 'live';
    await tick();
    chat.status = 'signin'; // who was not in the field is left where they are
    await tick();
    expect(document.activeElement).toBe(document.body);
  });

  it('goes on in the field when the last older page is in or a mouse pressed the Stop beside Send, but not a finger', async () => {
    vi.spyOn(chat, 'loadOlder').mockImplementation(async () => void (chat.hasOlder = false));
    vi.spyOn(chat, 'stop').mockResolvedValue(true);
    await show([running()]);
    for (const [pointerType, there] of [['touch', false], ['mouse', true]] as const) {
      const click = (name: string) => button(name).dispatchEvent(Object.assign(new MouseEvent('click', { bubbles: true, detail: 1 }), { pointerType }));
      field().blur();
      chat.hasOlder = true;
      await tick();
      click('Show older messages');
      await new Promise((r) => setTimeout(r, 0));
      expect(document.activeElement === field()).toBe(there);
      await type('a draft');
      field().blur();
      clock += 1000;
      click('Stop');
      await tick();
      expect(document.activeElement === field()).toBe(there);
      await type('');
    }
  });

  it('hears that the login has run out', async () => {
    await show([message()]);
    chat.status = 'signin';
    await tick();
    expect(screen.getByRole('status').textContent).toBe('Sign in again to chat.');
  });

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

describe('the field in a browser without field-sizing', () => {
  const height = (px: number) => vi.spyOn(HTMLTextAreaElement.prototype, 'scrollHeight', 'get').mockReturnValue(px);

  it('grows with its text and shrinks when it is sent', async () => {
    height(46);
    vi.spyOn(chat, 'send').mockImplementation(() => {});
    await show();
    height(120);
    await type('a\nb\nc\nd');
    expect(field().style.height).toBe('122px');
    height(46);
    await fireEvent.click(button('Send'));
    expect(field().style.height).toBe('48px');
  });

  it('is left to the browser that has it', async () => {
    vi.stubGlobal('CSS', { supports: () => true });
    await show();
    await type('a');
    expect(field().style.height).toBe('');
  });
});

const fixture = (name: string) => JSON.parse(readFileSync(join(__dirname, '../../../tests/fixtures/chat', name), 'utf8'));
const replies: {
  steps: NonNullable<Message['steps']>; summary: string; failed?: string; lines: string[][]; time?: string; earlier?: string;
}[] = [...fixture('steps.json'), ...fixture('step-failures.json')];
const tables: {
  name: string; markdown: string; streaming?: boolean; visible?: string; table: Omit<TableBlock, 'type'> | null;
}[] = fixture('tables.json');

describe('Chat steps', () => {
  for (const { steps, summary, failed, lines, time } of replies) {
    it(summary, async () => {
      const { container } = await show([time ? running('tool', { steps }) : message({ steps })]);
      const region = screen.getByRole('region', { name: 'Reply steps' });
      expect(region.textContent).toContain(time ? steps.items.at(-1)!.label : summary);
      expect(region.querySelector('.failed')?.textContent).toBe(failed);
      if (time) {
        expect(region.textContent).toContain(time);
        expect(region.textContent).toContain('This step is taking long.');
        expect(region.textContent).not.toContain(steps.items.at(-1)!.detail);
      }
      expect(region.querySelector('ol')).toBeNull();
      const toggle = button('Details');
      toggle.focus();
      await fireEvent.click(toggle);
      const panel = container.querySelector('#reply-details')!;
      expect(toggle.getAttribute('aria-expanded')).toBe('true');
      expect(toggle.getAttribute('aria-controls')).toBe(panel.id);
      expect(panel.querySelectorAll('.track[aria-hidden=true]')).toHaveLength(lines.length);
      expect(panel.querySelector('h2')?.textContent).toBe(time ? 'What Nous is doing' : 'What Nous did');
      if (time) expect(panel.textContent).toContain(steps.items.at(-1)!.detail);
      const rows = panel.querySelectorAll('li');
      expect(rows).toHaveLength(lines.length);
      lines.forEach(([words, seconds], i) => {
        expect(rows[i].textContent).toContain(words);
        expect(rows[i].querySelector('.time')?.textContent).toBe(seconds);
      });
    });
  }

  it('keeps the reason of a failed step in Details, and of no other finished step', async () => {
    const step = { kind: 'page', label: 'Read a web page', state: 'done', seconds: 2, count: 1 } as const;
    await show([message({ steps: { seconds: 9, items: [
      { ...step, detail: 'To see the prices' },
      { ...step, label: 'Used Lake Cabins Inc.', state: 'failed', detail: 'To check the opening times' },
    ] } })]);
    await fireEvent.click(button('Details'));
    const rows = document.querySelectorAll('#reply-details li');
    expect(rows[0].textContent).not.toContain('To see the prices');
    expect(rows[1].firstElementChild?.textContent).toBe('Used Lake Cabins Inc. It did not work.');
    expect(rows[1].querySelector('.detail')?.textContent).toBe('To check the opening times');
  });

  it.each([
    ['the label', [{ detail: 'To check the opening times' }], '1 step did not work: Read a web page.'],
    ['a label with its own full stop', [{ label: 'Looked up opening years..' }], '1 step did not work: Looked up opening years..'],
    ['a label with an ellipsis', [{ label: 'Read a long page…' }], '1 step did not work: Read a long page…'],
    ['nothing without a label', [{ label: ' ' }], '1 step did not work.'],
    ['their number', [{}, {}], '2 steps did not work.'],
  ])('names failed steps by %s and opens Details at the first', async (_, failures, words) => {
    const step = { kind: 'page', label: 'Read a web page', detail: null, state: 'done', seconds: 2, count: 1 } as const;
    const items = [...Array(9).fill(step), ...failures.map((f) => ({ ...step, state: 'failed', ...f })), ...Array(9).fill(step)];
    await show([message({ steps: { seconds: 60, items } })]);
    vi.spyOn(Element.prototype, 'getBoundingClientRect').mockImplementation(function (this: Element) {
      const row = [...(this.parentElement?.children ?? [])].indexOf(this);
      return (this.matches('li') ? { top: 100 + 50 * row, height: 50 } : { top: 100, height: 250 }) as DOMRect;
    });
    const line = button(words);
    for (const already of [false, true]) {
      if (already) document.querySelector('.contents')!.scrollTop = 0;
      await fireEvent.click(line);
      await vi.waitFor(() => expect(document.querySelector('.contents')!.scrollTop).toBe(9 * 50 - 100));
      expect(button('Details').getAttribute('aria-expanded')).toBe('true');
    }
  });

  it('keeps one line through twelve steps and follows only a reader at the end', async () => {
    const step = replies[0].steps.items[0];
    const m = running('tool', { steps: { seconds: 7, items: [step] } });
    const { container } = await show([m]);
    const line = screen.getByRole('region', { name: 'Reply steps' });
    expect(line.textContent).toContain('Nous is working');
    const open = button('Details');
    await fireEvent.click(open);
    const sheet = container.querySelector<HTMLDialogElement>('dialog#reply-details')!;
    const pane = sheet.querySelector<HTMLElement>('.contents')!;
    expect(document.activeElement).toBe(sheet.querySelector('button'));
    expect(document.documentElement.style.overflow).toBe('hidden');
    Object.defineProperties(pane, {
      scrollHeight: { get: () => pane.querySelectorAll('li').length * 50 },
      clientHeight: { value: 50 },
    });
    for (let i = 2; i <= 12; i++) {
      if (i === 6) pane.scrollTop = 10;
      chat.messages[0].steps!.items.push({ ...step, label: 'Step ' + i });
      await tick();
      await tick();
      expect(line.querySelector('li')).toBeNull();
      expect(pane.querySelectorAll('li')).toHaveLength(i);
      expect(pane.scrollTop).toBe(i < 6 ? 50 * i : 10);
    }
    chat.messages = [{ ...m, status: 'done', steps: replies[0].steps }];
    await tick();
    expect(sheet.querySelector('h2')?.textContent).toBe('What Nous did');
    expect(sheet.textContent).toContain('Thinking and writing');
    await fireEvent.click(sheet.querySelector('button')!);
    expect(container.querySelector('#reply-details')).toBeNull();
    expect(document.activeElement).toBe(open);
    expect(document.documentElement.style.overflow).toBe('');
    expect(open.getAttribute('aria-expanded')).toBe('false');
  });

  it.each([
    ['the newest reply beside the chat goes on with the next one', 1600, 1, 'What Nous is doing'],
    ['an older reply beside the chat stays', 1600, 0, 'What Nous did'],
    ['a sheet stays on its reply', 800, 1, 'What Nous did'],
  ])('Details of %s', async (_, width, opened, heading) => {
    const roomy = width === 1600;
    vi.stubGlobal('innerWidth', width);
    vi.stubGlobal('matchMedia', () => ({ matches: roomy, addEventListener() {}, removeEventListener() {} }));
    const old = [message({ steps: replies[0].steps }), message({ steps: replies[0].steps })];
    await show(old);
    await fireEvent.click(screen.getAllByRole('button', { name: 'Details' })[opened]);
    const next = running('tool', { steps: undefined });
    chat.messages = [...old, next];
    await tick();
    expect(document.querySelector('#reply-details h2')?.textContent).toBe('What Nous did');
    chat.messages = [...old, { ...next, steps: replies[1].steps }];
    await tick();
    expect(document.querySelector('#reply-details h2')?.textContent).toBe(heading);
  });

  describe('when a short thinking step disappears', () => {
    const thinking = () => running('thinking', { steps: { seconds: 1, items: [
      { kind: 'think', label: 'Thinking', state: 'running', count: 1, seconds: 1, detail: null },
    ] } });
    const writing = (reply: Message): Message => ({ ...reply, activity: { state: 'writing' }, steps: null });
    const contents = () => document.querySelector('#reply-details .contents')!.textContent!.trim();

    beforeEach(() => {
      vi.stubGlobal('innerWidth', 1600);
      vi.stubGlobal('matchMedia', () => ({ matches: true, addEventListener() {}, removeEventListener() {} }));
    });

    it('keeps the panel at the reply through writing and the next tool', async () => {
      const reply = thinking();
      await show([reply]);
      await fireEvent.click(button('Details'));
      chat.messages = [writing(reply)];
      await tick();
      expect(contents()).toBe('The next step appears here.');
      chat.messages = [{ ...reply, steps: replies[1].steps }];
      await tick();
      expect(contents()).toContain('Using the browser');
    });

    it('explains a quick reply that ends without a tool', async () => {
      const reply = thinking();
      await show([reply]);
      await fireEvent.click(button('Details'));
      chat.messages = [{ ...writing(reply), status: 'done', activity: null }];
      await tick();
      expect(screen.getByRole('complementary', { name: 'What Nous did' })).toBeTruthy();
      expect(contents()).toBe('Nous took no steps for this reply.');
    });

    it('follows a new reply once and never jumps back to the older one', async () => {
      const old = message({ steps: replies[0].steps });
      await show([old]);
      await fireEvent.click(button('Details'));
      const next = thinking();
      chat.messages = [old, next];
      await tick();
      expect(contents()).toContain('Thinking');
      chat.messages = [old, writing(next)];
      await tick();
      expect(contents()).toBe('The next step appears here.');
      chat.messages = [old, { ...writing(next), status: 'done' }];
      await tick();
      expect(contents()).toBe('Nous took no steps for this reply.');
      chat.messages.push(running('tool', { steps: replies[1].steps }));
      await tick();
      expect(contents()).toContain('Using the browser');
    });

    it('closes the empty panel when leaving the chat', async () => {
      const reply = thinking();
      await show([reply]);
      await fireEvent.click(button('Details'));
      chat.messages = [writing(reply)];
      await tick();
      expect(contents()).toBe('The next step appears here.');
      location.hash = '#/';
      await vi.waitFor(() => expect(document.querySelector('#reply-details')).toBeNull());
    });

    it('respects an older selection when the latest step disappears and returns', async () => {
      const old = message({ steps: replies[0].steps });
      const next = thinking();
      await show([old, next]);
      await fireEvent.click(screen.getAllByRole('button', { name: 'Details' })[0]);
      chat.messages = [old, writing(next)];
      await tick();
      expect(contents()).toContain('Built a card');
      chat.messages = [old, { ...next, steps: replies[1].steps }];
      await tick();
      expect(contents()).toContain('Built a card');
    });
  });

  it('keeps one panel beside the thread, switches replies and closes on New chat', async () => {
    vi.stubGlobal('innerWidth', 1600);
    vi.stubGlobal('matchMedia', () => ({ matches: true, addEventListener() {}, removeEventListener() {} }));
    vi.spyOn(chat, 'startNew').mockResolvedValue(true);
    await show([message({ steps: replies[0].steps }), running('tool', { steps: replies[1].steps })]);
    const [first, second] = screen.getAllByRole('button', { name: 'Details' });
    await fireEvent.click(first);
    expect(screen.getByRole('complementary', { name: 'What Nous did' })).toBeTruthy();
    await fireEvent.click(second);
    expect(first.getAttribute('aria-expanded')).toBe('false');
    expect(screen.getByRole('complementary', { name: 'What Nous is doing' })).toBeTruthy();
    await fireEvent.click(second);
    expect(document.querySelector('#reply-details')).toBeNull();
    await fireEvent.click(first);
    await fireEvent.click(button('New chat'));
    expect(document.querySelector('#reply-details')).toBeNull();
  });

  it('keeps the running words and clock together beside Details', async () => {
    const { container } = await show([running('tool', { steps: replies[1].steps })]);
    const progress = container.querySelector('.live .progress')!;
    expect(progress.querySelector('strong')?.textContent).toBe('Using the browser');
    expect(progress.querySelector('.time')?.textContent).toBe('3 min 11 sec');
    expect(progress.contains(button('Details'))).toBe(false);
  });

  it.each([true, false])('restores the end only for a reader who was there before Details (%s)', async (follow) => {
    let height = 1500;
    let top = 900;
    const move = vi.fn();
    vi.stubGlobal('innerHeight', 600);
    vi.stubGlobal('scrollTo', move);
    vi.spyOn(document.documentElement, 'scrollHeight', 'get').mockImplementation(() => height);
    vi.spyOn(window, 'scrollY', 'get').mockImplementation(() => top);
    const reply = running('tool', { steps: replies[1].steps });
    await show([reply]);
    await fireEvent.scroll(window);
    if (!follow) {
      top = 200;
      await fireEvent.scroll(window);
    }
    await fireEvent.click(button('Details'));
    move.mockClear();
    height = 2800;
    chat.messages = [{ ...reply, status: 'done', steps: replies[0].steps }];
    await tick();
    expect(move).not.toHaveBeenCalled();
    // Back restores the original position. Only a later scroll can catch up with the reply.
    window.addEventListener('popstate', () => move.mockClear(), { once: true });
    await fireEvent.click(button('Close'));
    await vi.waitFor(() => expect(history.state?.replyDetails).toBeFalsy());
    await new Promise(requestAnimationFrame);
    if (follow) expect(move).toHaveBeenCalledWith(0, 2800);
    else expect(move).not.toHaveBeenCalled();
    top = 2200;
    await fireEvent.scroll(window);
  });

  it('dismisses Details if the chat is switched off', async () => {
    await show([message({ steps: replies[0].steps })]);
    await fireEvent.click(button('Details'));
    expect(screen.getByText('What Nous did')).toBeTruthy();
    chat.status = 'off';
    await tick();
    expect(document.querySelector('#reply-details')).toBeNull();
    expect(document.documentElement.style.overflow).toBe('');
  });

  it('keeps legacy activity for a null timeline', async () => {
    await show([running('thinking', { steps: null })]);
    expect(screen.getByText('Thinking')).toBeTruthy();
    expect(screen.queryByRole('button', { name: 'Details' })).toBeNull();
    expect(screen.queryByRole('region', { name: 'Reply steps' })).toBeNull();
  });

  it('counts from the last read, says the new step once and omits Stop for Telegram', async () => {
    const steps = structuredClone(replies[1].steps);
    steps.items.at(-1)!.seconds = 59;
    const { container } = await show([running('tool', { steps, origin: 'telegram' })]);
    const said = container.querySelector('.sr[role=status]')!;
    const first = said.textContent;
    expect(first).toContain('Using the browser');
    expect(screen.queryByText(/This step is taking long/)).toBeNull();
    clock += 1000;
    await vi.waitFor(() => expect(screen.getByText('This step is taking long.')).toBeTruthy(), { timeout: 2500 });
    expect(said.textContent).toBe(first);
    expect(screen.queryByRole('button', { name: 'Stop' })).toBeNull();
    chat.messages[0].steps!.items.at(-1)!.label = 'Reading a web page';
    chat.messages[0].steps!.items.at(-1)!.kind = 'page';
    await tick();
    expect(said.textContent).toBe('Reading a web page');
  });
});

describe('the still sign at the end of the newest reply', () => {
  const signs = (root: ParentNode) => [...root.querySelectorAll('.reply')].map((reply) => reply.querySelectorAll('svg.still').length);

  it('stands beside the time, only at the newest reply, until the next message of the owner', async () => {
    const { container } = await show([message(), message()]);
    expect(signs(container)).toEqual([0, 1]);
    const line = container.querySelector('svg.still')!.parentElement!;
    expect(line.querySelector('.meta time')).toBeTruthy();
    expect(container.querySelectorAll('.reply .meta')).toHaveLength(2);

    chat.messages.push(message({ role: 'result', parts: [{ type: 'text', text: 'Finished: Garden', update: 18 }] }));
    await tick();
    expect(signs(container)).toEqual([0, 1]);
    chat.messages.push(message({ role: 'new', parts: [] }));
    await tick();
    expect(signs(container)).toEqual([0, 1]);
    chat.pending = [{ clientId: 'c', text: 'Next', state: 'sending' } as (typeof chat.pending)[number]];
    await tick();
    expect(signs(container)).toEqual([0, 0]);
    chat.pending = [];
    // A message of the owner with a file and no words.
    const file = { type: 'file', id: 'f', name: 'plan.pdf', size: 9, media_type: 'application/pdf' } as Part;
    chat.messages.push(message({ role: 'user', parts: [file] }));
    await tick();
    expect(container.querySelector('svg.still')).toBeNull();
    chat.messages.push(running('thinking'));
    await tick();
    expect(signs(container)).toEqual([0, 0, 0]);
    expect(container.querySelectorAll('.reply svg')).toHaveLength(1);
  });

  it.each([['failed', 'Failed'], ['stopped', 'Stopped']])('stands at a reply that %s, on the line that says so', async (status, words) => {
    const { container } = await show([message({ status: status as Message['status'], parts: [] })]);
    expect(container.querySelector('svg.still')!.parentElement!.textContent).toContain(words);
  });
});

describe('Copy under a whole reply', () => {
  afterEach(() => {
    vi.useRealTimers();
    Reflect.deleteProperty(navigator, 'clipboard');
  });

  it('appears before Details and copies only the reply once', async () => {
    const writeText = vi.fn().mockResolvedValue(undefined);
    Object.defineProperty(navigator, 'clipboard', { configurable: true, value: { writeText } });
    const { container } = await show([message({ steps: replies[0].steps, parts: [
      { type: 'text', text: 'The **path** is open.' },
      fixture('web-media.json')[1].part,
    ] })]);
    const copy = button('Copy reply');
    const toggle = button('Details');
    expect(copy.parentElement).toBe(toggle.parentElement);
    expect(copy.compareDocumentPosition(toggle) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
    expect(toggle.getAttribute('aria-expanded')).toBe('false');
    vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] });
    await fireEvent.click(copy);
    expect(writeText).toHaveBeenCalledExactlyOnceWith('The path is open.\n\nTides in a minute\nhttps://youtu.be/Abcd1234_ef');
    expect(copy.textContent).toBe('Copied');
    const announcements = container.querySelectorAll('[role=status]');
    expect([...announcements].map(n => n.textContent)).toEqual(['Copied']);
    await vi.advanceTimersByTimeAsync(2000);
    expect(copy.textContent).toBe('Copy');
    expect(announcements[0].textContent).toBe('');
  });

  it('includes older, stopped and failed replies and excludes empty replies and other roles', async () => {
    await show([
      message({ status: 'stopped' }), message({ status: 'failed' }), message({ status: 'interrupted' }),
      message({ role: 'user' }), message({ parts: [] }), message({ parts: [fixture('cards.json')[0].part] }),
      message({ role: 'result', parts: [{ type: 'text', text: 'Finished', update: 18 }] }),
      running(), message(),
    ]);
    const copies = screen.getAllByRole('button', { name: 'Copy reply' });
    expect(copies).toHaveLength(4);
    expect(copies[0].closest('.meta')).toBeTruthy();
    expect(copies[3].parentElement?.querySelector('svg.still')).toBeTruthy();
    chat.messages.at(-2)!.status = 'done';
    await tick();
    expect(screen.getAllByRole('button', { name: 'Copy reply' })).toHaveLength(5);
  });

  it('selects the whole plain reply when writing fails without disturbing the quote', async () => {
    const writeText = vi.fn().mockRejectedValue(new Error('disabled'));
    Object.defineProperty(navigator, 'clipboard', { configurable: true, value: { writeText } });
    const { container } = await show([message({ parts: [{ type: 'text', text: '> **Rain** today.\n\nTake a coat.' }] })]);
    vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] });
    await fireEvent.click(button('Copy reply'));
    await tick();
    expect(getSelection()?.toString()).toBe('Rain today.\n\nTake a coat.');
    expect(container.querySelector('blockquote strong')?.textContent).toBe('Rain');
    expect(container.querySelector('.fallback')?.textContent).toContain('Selected. Copy it with the keyboard or the menu.');
    await vi.advanceTimersByTimeAsync(8000);
    expect(container.querySelector('.fallback')).toBeNull();
  });
});

describe('Copy on a block of a reply', () => {
  const draft = 'Hello Alex,\n\nthe **plan** for next week <b>stands</b>.';
  const reply = () => show([message({ parts: [{ type: 'text', text: '```text\n' + draft + '\n```\n\n```bash\nnpm test\n```' }] })]);
  afterEach(() => {
    vi.useRealTimers();
    Reflect.deleteProperty(navigator, 'clipboard'); // jsdom has none
  });

  for (const { markdown, copy } of fixture('quotes.json')) {
    it('copies a whole quote once as plain text: ' + copy, async () => {
      const writeText = vi.fn().mockResolvedValue(undefined);
      Object.defineProperty(navigator, 'clipboard', { configurable: true, value: { writeText } });
      const { container } = await show([message({ parts: [{ type: 'text', text: markdown }] })]);
      const quote = container.querySelector('blockquote')!;
      expect(quote.querySelectorAll('button')).toHaveLength(1);
      expect(quote.querySelector('pre')).toBeNull();
      await fireEvent.click(button('Copy'));
      expect(writeText).toHaveBeenCalledWith(copy);
      expect(button('Copied')).toBeTruthy();
    });
  }

  it('only the open quote waits and the clipboard fallback selects plain words with addresses', async () => {
    const text = '> First.\n\n> [Meet](https://example.org) **here**.\n';
    const { container } = await show([running('writing', { parts: [{ type: 'text', text }] })]);
    const [ready, growing] = [...container.querySelectorAll('blockquote button')];
    expect(ready.getAttribute('aria-disabled')).toBe('false');
    expect(growing.getAttribute('aria-disabled')).toBe('true');
    await fireEvent.click(growing);
    expect(container.textContent).not.toContain('Selected.');
    chat.messages[0].status = 'done';
    await tick();
    await fireEvent.click(growing);
    await tick();
    expect(getSelection()?.toString()).toBe('Meet (https://example.org) here.');
  });

  it('copies the exact words, says so for two seconds and names the language of code', async () => {
    const writeText = vi.fn().mockResolvedValue(undefined);
    Object.defineProperty(navigator, 'clipboard', { configurable: true, value: { writeText } });
    const { container } = await reply();
    const [words, code] = [...container.querySelectorAll('.block')];
    expect(words.querySelector('pre')?.textContent).toBe(draft);
    expect(words.querySelector('code, strong, b')).toBeNull();
    expect(code.querySelector('.lang')?.textContent).toBe('bash');
    expect(code.querySelector('code')?.textContent).toBe('npm test');

    vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] });
    await fireEvent.click(words.querySelector('button')!);
    await tick();
    expect(writeText).toHaveBeenCalledWith(draft);
    expect(words.querySelector('button')?.textContent).toBe('Copied');
    expect(words.querySelector('[role=status]')?.textContent).toBe('Copied');
    expect(code.querySelector('button')?.textContent).toBe('Copy');
    vi.advanceTimersByTime(1999);
    await tick();
    expect(words.querySelector('button')?.textContent).toBe('Copied');
    vi.advanceTimersByTime(1);
    await tick();
    expect(words.querySelector('button')?.textContent).toBe('Copy');
    expect(words.querySelector('[role=status]')?.textContent).toBe('');
  });

  it('waits while the block is still being written', async () => {
    const writeText = vi.fn().mockResolvedValue(undefined);
    Object.defineProperty(navigator, 'clipboard', { configurable: true, value: { writeText } });
    const text = '```bash\nnpm test\n```\n\n```text\nHello Al';
    const { container } = await show([running('writing', { parts: [{ type: 'text', text }] })]);
    const [ready, growing] = [...container.querySelectorAll('.block button')];
    expect(ready.getAttribute('aria-disabled')).toBe('false');
    expect(growing.getAttribute('aria-disabled')).toBe('true');
    await fireEvent.click(growing);
    expect(writeText).not.toHaveBeenCalled();
    chat.messages[0].status = 'stopped';
    await tick();
    await fireEvent.click(growing);
    expect(writeText).toHaveBeenCalledWith('Hello Al');
  });

  it('selects the words and says so where there is no clipboard', async () => {
    const { container } = await reply();
    const words = container.querySelector('.block')!;
    await fireEvent.click(words.querySelector('button')!);
    await tick();
    expect(getSelection()?.toString()).toBe(draft);
    expect(words.querySelector('button')?.textContent).toBe('Copy');
    expect(words.querySelector('.lang')?.textContent).toMatch(/^Selected\./);
    expect(words.querySelector('[role=status]')?.textContent).toMatch(/^Selected\./);
  });
});

describe('Chat tables', () => {
  for (const { name, markdown, streaming, visible, table } of tables) {
    it(name, () => {
      const blocks = parseMarkdown(markdown, { tables: true, streaming });
      expect(blocks.filter((b) => b.type === 'table')).toEqual(table ? [{ type: 'table', ...table }] : []);
      if (visible) {
        expect(blocks).toEqual(parseMarkdown(visible));
        expect(parseMarkdown(markdown, { tables: true })).toEqual(parseMarkdown(markdown));
      }
    });
  }

  it('draws inline markup, keeps dangerous addresses out and leaves a card as plain text', async () => {
    const text = tables[3].markdown + '\n| Here | [Bad](javascript:ignored) | $3 |';
    await show([message({ parts: [{ type: 'text', text }] })]);
    const region = screen.getByRole('region', { name: 'Table in the reply' });
    expect(region.tabIndex).toBe(0);
    expect(region.querySelector('th strong')?.textContent).toBe('Place');
    expect(region.querySelector('td code')?.textContent).toBe('A1');
    expect(region.querySelector('td.end')?.textContent).toBe('$12.50');
    expect(region.querySelectorAll('a')).toHaveLength(1);
    expect(region.querySelector('a')?.href).toBe('https://example.org/map');
    const { container } = render(Text, { surfaceId: '', comp: { id: 'note', component: 'Text', text: 'A|B\n-|-\n1|2' } });
    expect(container.querySelector('table')).toBeNull();
    expect(container.querySelector('p')?.textContent).toBe('A|B\n-|-\n1|2');
  });

  it('draws the line of a short row to the end of the header', async () => {
    const { markdown } = tables.find((t) => t.name === 'Short and long rows preserve every cell')!;
    await show([message({ parts: [{ type: 'text', text: markdown }] })]);
    const rows = [...screen.getByRole('region', { name: 'Table in the reply' }).querySelectorAll('tbody tr')];
    expect(rows.map((row) => [...row.querySelectorAll('td')].map((cell) => [cell.textContent, cell.colSpan]))).toEqual([
      [['One', 1], ['Park', 1], ['', 1]],
      [['Two', 1], ['Port', 1], ['9', 1], ['Late', 1]],
    ]);
  });

  it('consumes a tall ragged table without expanding it to a rectangle', () => {
    const width = 5000;
    const src = 'a|'.repeat(width) + '\n' + '-|'.repeat(width) + '\n' + 'x|y\n'.repeat(width);
    const [table] = parseMarkdown(src, { tables: true });
    expect(table.type === 'table' && table.cells.flat().length).toBe(2 * width);
  });
});


const charts: { name: string; part?: {type: string; chart?: Chart; text?: string}; error?: string;
  table?: string; sentence?: string; axis?: number[] }[] = fixture('charts.json');

describe('charts in the chat', () => {
  for (const sample of charts) {
    it(sample.name, async () => {
      if (sample.error) {
        await show([running('tool', { parts: [], steps: {seconds: 2, items: [
          {kind: 'chart', label: 'Drew a chart', detail: null, state: 'failed', seconds: 1, count: 1},
        ]} })]);
        await fireEvent.click(button('Details'));
        expect(screen.getByText('Drew a chart. It did not work.')).toBeTruthy();
        expect(screen.queryByRole('figure')).toBeNull();
        return;
      }
      const {container} = await show([message({ parts: [sample.part!] })]);
      const chart = sample.part?.chart;
      if (chart) {
        expect(sentence(chart)).toBe(sample.sentence);
        const expected = parseMarkdown(sample.table!, {tables: true}).find((block) => block.type === 'table');
        expect(numbers(chart)).toEqual(expected);
        expect(container.querySelector('[aria-label="' + sample.sentence + '"]') ||
          container.querySelector('figure .sr')?.textContent === sample.sentence).toBeTruthy();
        if (chart.kind !== 'figures') expect(axis(chart)?.ticks ?? []).toEqual(sample.axis);
        if (sample.name === 'Four') {
          const lines = [...container.querySelectorAll('polyline')];
          expect(new Set(lines.map((line) => line.getAttribute('stroke-dasharray'))).size).toBe(4);
          expect(new Set(lines.map((line) => line.getAttribute('stroke'))).size).toBe(4);
        }
        if (sample.name === 'Gap') expect(container.querySelectorAll('polyline')).toHaveLength(2);
        if (sample.name === 'Mixed') {
          const [negative, positive] = [...container.querySelectorAll<HTMLElement>('.vtrack i')];
          expect(parseFloat(negative.style.height) + parseFloat(negative.style.bottom)).toBe(parseFloat(positive.style.bottom));
        }
        if (sample.name !== 'Empty') {
          const control = button('Show numbers');
          control.focus();
          await fireEvent.click(control, {detail: 0});
          expect(button('Hide numbers')).toBe(document.activeElement);
        }
      }
      const table = screen.getByRole('table');
      expect(table.querySelectorAll('tbody tr')).toHaveLength(chart ? numbers(chart).cells.length : 13);
    });
  }

  it.each([[5, 360], [12, 360], [12, 560]])('fits %i bars in a %i px plot and responds to resizing', async (count, width) => {
    let resize!: (width: number) => void;
    vi.stubGlobal('ResizeObserver', class {
      constructor(private callback: () => void) {}
      observe(node: HTMLElement) {
        if (node.classList.contains('bars')) resize = (width) => {
          Object.defineProperty(node, 'clientWidth', { configurable: true, value: width });
          this.callback();
        };
      }
      disconnect() {}
    });
    const labels = Array.from({ length: count }, (_, i) => 'Shelf ' + i);
    const values = labels.map((_, i) => i === 1 ? null : i - 2);
    const chart: Chart = { kind: 'bar', title: 'Stock', unit: 'kg', labels, series: [{ name: 'Clay', values }] };
    const {container} = await show([message({parts: [{type: 'chart', chart}]})]);
    resize(width);
    await tick();
    const rows = () => [...container.querySelectorAll('.bars .hrow .val')].map((el) => el.textContent);
    expect(rows()).toEqual(values.map((v) => String(v ?? '–')));
    expect(container.querySelectorAll('.hrow i.neg')).toHaveLength(1);
    expect(screen.getByRole('img', {name: sentence(chart)})).toBeTruthy();
    if (count === 5) {
      resize(560);
      await tick();
      expect(container.querySelectorAll('.vcol')).toHaveLength(5);
      resize(width);
      await tick();
      expect(rows()).toHaveLength(5);
    }
  });

  it('moves the rule to earlier and later dates and reads every series', async () => {
    const {container} = await show([message({parts: [charts.find((c) => c.name === 'Four')!.part!]})]);
    const plot = screen.getByRole('slider');
    plot.focus();
    await fireEvent.keyDown(plot, {key:'ArrowLeft'});
    expect(plot.getAttribute('aria-valuetext')).toBe('Dec 11: Cups 5 pcs, Bowls 8 pcs, Plates 6 pcs, Jugs 4 pcs');
    expect(container.querySelectorAll('circle')).toHaveLength(4);
    await fireEvent.keyDown(plot, {key:'ArrowRight'});
    expect(plot.getAttribute('aria-valuetext')).toContain('Dec 12: Cups 8 pcs');
  });
});

const files: { part: FilePart; fallback: Part; meta: string; description: string }[] = fixture('files.json');

describe('outgoing chat files', () => {
  for (const { part, fallback, meta, description } of files) {
    it(part.name, async () => {
      vi.stubGlobal('fetch', vi.fn().mockResolvedValue({ status: 200 }));
      const { container } = await show([message({ parts: [part] })]);
      expect(fileInfo(part)).toBe(meta);
      const path = '/conversation/files/' + part.id;
      if (part.type === 'image') {
        const img = screen.getByRole('img', { name: description }) as HTMLImageElement;
        expect(img.getAttribute('src')).toBe(path);
        expect(img.width).toBe(part.width);
        expect(img.height).toBe(part.height);
        expect(button(description).style.width).toBe(Math.min(part.width!, 320 * part.width! / part.height!) + 'px');
        if (part.caption) expect(container.querySelector('figcaption')?.textContent).toBe(part.caption);
      } else if (part.type === 'video') {
        const video = container.querySelector('video')!;
        expect(video.getAttribute('src')).toBe(path);
        expect(video.playsInline && !video.autoplay).toBe(true);
        if (part.preview) {
          expect(video.getAttribute('poster')).toBe(path + '?preview=1');
          expect(video.preload).toBe('none');
          const label = description + ', 1 minute 24 seconds';
          expect(video.getAttribute('aria-label')).toBe(label);
          const play = button('Play ' + label);
          expect(play.textContent).toContain('1:24');
          video.play = vi.fn().mockResolvedValue(undefined);
          await fireEvent.click(play);
          expect(video.play).toHaveBeenCalledOnce();
          expect(container.contains(play)).toBe(false);
        } else {
          expect(video.getAttribute('aria-label')).toBe(description);
          expect(video.hasAttribute('poster')).toBe(false);
          expect(video.preload).toBe('metadata');
        }
        expect(video.controls).toBe(true);
        expect(video.style.aspectRatio).toBe(part.width ? '640 / 480' : '16 / 9');
        expect(screen.getByText(description)).toBeTruthy();
        expect(screen.getByRole('link', { name: 'Save' }).getAttribute('href')).toBe(path + '?download=1');
        await fireEvent.error(video);
        expect(screen.getByText('This video cannot be played here.')).toBeTruthy();
        expect(screen.getByRole('link', { name: 'Save' }).getAttribute('download')).toBe(part.name);
      } else if (part.media_type.startsWith('audio/')) {
        const audio = container.querySelector('audio')!;
        expect(audio.getAttribute('src')).toBe(path);
        expect(audio.controls && !audio.autoplay && audio.preload === 'none').toBe(true);
        expect(audio.getAttribute('aria-label')).toBe(description);
        expect(container.querySelector('figcaption')?.textContent).toContain(description);
        expect(screen.getByRole('link', { name: 'Save' }).getAttribute('href')).toBe(path + '?download=1');
        await fireEvent.error(audio);
        expect(screen.getByText('This audio cannot be played here.')).toBeTruthy();
        expect(container.querySelector('audio')).toBeNull();
        expect(screen.getByRole('link', { name: 'Save' }).getAttribute('download')).toBe(part.name);
        await fireEvent.click(screen.getByRole('button', { name: 'Try again' }));
        const retry = container.querySelector('audio')!;
        expect(retry.getAttribute('src')).toBe(path + '?retry=1');
        expect(retry.controls && !retry.autoplay).toBe(true);
        expect(screen.queryByText('This audio cannot be played here.')).toBeNull();
      } else {
        expect(container.querySelector('.file .name')?.textContent).toBe(part.name);
        expect(screen.getByText(meta)).toBeTruthy();
        expect(screen.getByRole('link', { name: 'Save' }).getAttribute('href')).toBe(path + '?download=1');
      }
      chat.messages = [message({parts: [fallback]})];
      await tick();
      expect(container.textContent).toContain(fallback.text);
    });
  }

  it('plays one sound at a time, and says when audio is no longer kept', async () => {
    const head = vi.fn().mockResolvedValue({ status: 200 });
    vi.stubGlobal('fetch', head);
    const [tune, reading, clouds] = ['evening tune.mp3', 'reading.m4a', 'clouds.webm']
      .map((name) => files.find(({ part }) => part.name === name)!.part);
    const { container } = await show([message({ parts: [tune, reading] }), message({ id: 90, parts: [clouds] })]);
    const media = [...container.querySelectorAll<HTMLMediaElement>('audio, video')];
    expect(media).toHaveLength(3);
    for (const one of media) one.pause = vi.fn();
    for (const [i, one] of media.entries()) {
      one.dispatchEvent(new Event('play'));
      expect(one.pause).toHaveBeenCalledTimes(i);
      for (const other of media.slice(i + 1)) expect(other.pause).toHaveBeenCalledTimes(i + 1);
    }
    head.mockResolvedValue({ status: 404 });
    chat.messages = [message({ id: 91, parts: [tune] })];
    expect(await screen.findByText('No longer kept')).toBeTruthy();
    expect(container.querySelector('audio')).toBeNull();
    expect(screen.queryByRole('link', { name: 'Save' })).toBeNull();
  });

  it('opens a picture from the keyboard and restores focus on close', async () => {
    const {container} = await show([message({ parts: [files[0].part] })]);
    const opener = button(files[0].description);
    const modal = container.querySelector('dialog')!;
    modal.showModal = () => modal.setAttribute('open', '');
    modal.close = () => { modal.removeAttribute('open'); modal.dispatchEvent(new Event('close')); };
    opener.focus();
    await fireEvent.click(opener, {detail: 0});
    expect(screen.getByRole('dialog', { name: files[0].part.name })).toBe(modal);
    expect(modal.querySelector('img')?.alt).toBe(files[0].description);
    expect(screen.getByRole('link', {name: 'Save'}).getAttribute('download')).toBe(files[0].part.name);
    button('Close').focus();
    await fireEvent.click(button('Close'));
    expect(document.activeElement).toBe(opener);
    await fireEvent.click(opener);
    await fireEvent.click(modal);
    expect(modal.open).toBe(false);
  });

  it('retries a transient image failure and reports an evicted image or document', async () => {
    const head = vi.fn().mockResolvedValueOnce({status: 503}).mockResolvedValue({status: 404});
    vi.stubGlobal('fetch', (path: string) =>
      path === '/conversation/voice' ? Promise.resolve(Response.json({ provider: 'device' })) : head());
    const {part} = files[0];
    await show([message({ parts: [part] })]);
    await fireEvent.error(screen.getByRole('img'));
    expect(screen.getByText(/This picture could not be loaded/)).toBeTruthy();
    await fireEvent.click(button('Try again'));
    const retried = screen.getByRole('img');
    expect(retried.getAttribute('src')).toContain('?retry=1');
    await fireEvent.error(retried);
    expect(await screen.findByText('No longer kept')).toBeTruthy();
    chat.messages = [message({ parts: [files[4].part] })];
    await tick();
    expect(await screen.findByText('No longer kept')).toBeTruthy();
    expect(screen.queryByRole('link', {name: 'Save'})).toBeNull();
  });
});

describe('files in the message field', () => {
  const photo = new File(['abc'], 'morning.png', { type: 'image/png' });
  const saved: FilePart = { type: 'image', media_type: 'image/png', size: 3, name: photo.name, id: 'one', width: 12, height: 8 };

  it('keeps the draft through an upload failure, retries that file and waits for the upload', async () => {
    const send = vi.spyOn(chat, 'send').mockImplementation(() => {});
    const upload = vi.spyOn(chat, 'upload').mockRejectedValueOnce(new Error('No space.')).mockResolvedValueOnce(saved);
    const { container } = await show();
    await type('look');
    const input = container.querySelector('input[type=file]') as HTMLInputElement;
    expect(input.multiple).toBe(true);
    expect(input.accept).toContain('image/jpeg');
    await fireEvent.change(input, { target: { files: [photo] } });
    expect(screen.getByRole('alert').textContent).toBe('No space.');
    expect(button('Send').getAttribute('aria-disabled')).toBe('true');
    await fireEvent.keyDown(field(), { key: 'Enter' });
    expect(send).not.toHaveBeenCalled();
    expect(field().value).toBe('look');
    await fireEvent.click(button('Try again'));
    expect(upload).toHaveBeenCalledTimes(2);
    expect(screen.getByText('Ready')).toBeTruthy();
    await fireEvent.keyDown(field(), { key: 'Enter' });
    expect(send).toHaveBeenCalledWith('look', [saved]);
    expect(screen.queryByText('Ready')).toBeNull();
  });

  it.each([true, false])('keeps an upload on a visit to Updates (finishes there: %s)', async (away) => {
    let finish!: (file: FilePart) => void;
    const upload = vi.spyOn(chat, 'upload').mockImplementation((_file, _signal, progress) => {
      progress(45);
      return new Promise((resolve) => finish = resolve);
    });
    vi.spyOn(chat, 'updates').mockResolvedValue({ updates: [], more: false, unread: 0 });
    const send = vi.spyOn(chat, 'send').mockImplementation(() => {});
    await show();
    await type('Garden');
    await fireEvent.paste(field(), { clipboardData: { files: [photo] } });
    location.hash = '#/updates';
    await screen.findByText(/Nothing yet. Reports/);
    expect(upload.mock.calls[0][1].aborted).toBe(false);
    if (away) finish(saved);
    location.hash = '#/chat';
    await screen.findByLabelText('Message');
    if (!away) {
      expect((screen.getByRole('progressbar') as HTMLProgressElement).value).toBe(45);
      expect(button('Send').getAttribute('aria-disabled')).toBe('true');
      finish(saved);
    }
    await screen.findByText('Ready');
    expect(upload).toHaveBeenCalledTimes(1);
    await fireEvent.keyDown(field(), { key: 'Enter' });
    expect(send).toHaveBeenCalledWith('Garden', [saved]);
    expect(screen.queryByText('Ready')).toBeNull();
  });

  it('keeps a chosen file on a visit to Cards', async () => {
    const upload = vi.spyOn(chat, 'upload').mockResolvedValue(saved);
    const send = vi.spyOn(chat, 'send').mockImplementation(() => {});
    await show();
    await type('Garden');
    await fireEvent.paste(field(), { clipboardData: { files: [photo] } });
    await screen.findByText('Ready');
    location.hash = '#/';
    await vi.waitFor(() => expect(screen.queryByLabelText('Message')).toBeNull());
    location.hash = '#/chat';
    await screen.findByLabelText('Message');
    expect(screen.getByText('Ready')).toBeTruthy();
    expect(upload).toHaveBeenCalledTimes(1);
    expect(upload.mock.calls[0][1].aborted).toBe(false);
    await fireEvent.keyDown(field(), { key: 'Enter' });
    expect(send).toHaveBeenCalledWith('Garden', [saved]);
  });

  it('still cancels an upload when the page closes on Updates', async () => {
    const upload = vi.spyOn(chat, 'upload').mockImplementation(() => new Promise(() => {}));
    vi.spyOn(chat, 'updates').mockResolvedValue({ updates: [], more: false, unread: 0 });
    const view = await show();
    await fireEvent.paste(field(), { clipboardData: { files: [photo] } });
    location.hash = '#/updates';
    await screen.findByText(/Nothing yet. Reports/);
    view.unmount();
    expect(upload.mock.calls[0][1].aborted).toBe(true);
  });

  it('cancels a transfer on Remove and leaves a plain paste alone', async () => {
    const upload = vi.spyOn(chat, 'upload').mockImplementation((_file, _signal, progress) => {
      progress(33);
      return new Promise(() => {});
    });
    await show();
    expect(await fireEvent.paste(field(), { clipboardData: { files: [] } })).toBe(true);
    const cells = { types: ['text/plain', 'image/png'], files: [photo] };
    expect(await fireEvent.paste(field(), { clipboardData: cells })).toBe(true);
    expect(upload).not.toHaveBeenCalled();
    expect(await fireEvent.paste(field(), { clipboardData: { files: [photo] } })).toBe(false);
    expect((screen.getByRole('progressbar') as HTMLProgressElement).value).toBe(33);
    await fireEvent.click(button('Remove'));
    expect(upload.mock.calls[0][1].aborted).toBe(true);
    expect(screen.queryByRole('progressbar')).toBeNull();
  });

  it('identifies the files already in the draft when adding another', async () => {
    const upload = vi.spyOn(chat, 'upload').mockResolvedValueOnce(saved).mockResolvedValueOnce({ ...saved, id: 'two' });
    await show();
    const clipboardData = { files: [photo], types: ['image/png'] };
    await fireEvent.paste(field(), { clipboardData });
    await tick();
    await fireEvent.paste(field(), { clipboardData });
    expect(upload.mock.calls[0][3]).toEqual([]);
    expect(upload.mock.calls[1][3]).toEqual(['one']);
  });

  it('takes at most five from a drop and sends files alone in order', async () => {
    const send = vi.spyOn(chat, 'send').mockImplementation(() => {});
    let index = 0;
    const upload = vi.spyOn(chat, 'upload').mockImplementation(async () => ({ ...saved, id: String(++index) }));
    await show();
    const dataTransfer = { types: ['Files'], files: Array(6).fill(photo) };
    expect(await fireEvent.drop(document.body, { dataTransfer })).toBe(false);
    expect(upload).toHaveBeenCalledTimes(5);
    expect(document.getElementById('chat-line')?.textContent).toBe('Attach up to five files per message.');
    await fireEvent.click(screen.getAllByText('Remove')[2]);
    await fireEvent.keyDown(field(), { key: 'Enter' });
    expect(send.mock.calls[0][0]).toBe('');
    expect(send.mock.calls[0][1]?.map((f) => f.id)).toEqual(['1', '2', '4', '5']);
  });

  it('opens a picture from the owner and shows their text literally', async () => {
    const { container } = await show([message({ role: 'user', parts: [{ type: 'text', text: '*hello*' }, saved] })]);
    expect(screen.getByText('*hello*')).toBeTruthy();
    expect(container.querySelector('.mine img')?.getAttribute('src')).toBe('/conversation/files/one');
    expect(button(photo.name).getAttribute('aria-haspopup')).toBe('dialog');
  });
});

it('lets the owner correct an aggregate text limit before sending', async () => {
  let id = 0;
  vi.spyOn(chat, 'upload').mockImplementation(async (file) => ({
    id: String(id++), name: file.name, type: 'file', size: 1048576, media_type: 'text/plain', width: null, height: null,
  }));
  const { container } = await show();
  const files = ['one.txt', 'two.txt', 'three.txt'].map((name) => new File(['text'], name));
  await type('Compare');
  await fireEvent.change(container.querySelector('input[type=file]')!, { target: { files } });
  expect(button('Send').getAttribute('aria-disabled')).toBe('true');
  expect(document.getElementById('chat-line')?.textContent).toContain('2 MB');
  await fireEvent.click(screen.getAllByText('Remove')[0]);
  expect(button('Send').getAttribute('aria-disabled')).toBe('false');
  expect(field().value).toBe('Compare');
});

describe('updates', () => {
  const sample = fixture('updates.json');

  it('keeps the current reply running when a result arrives and links to the report', async () => {
    chat.unread = 156;
    await show([running(), ...sample.chat.messages]);
    expect(screen.getByRole('link', { name: /Updates.*99\+/ })).toBeTruthy();
    expect(screen.getByRole('link', { name: 'Finished: Garden plan' }).getAttribute('href')).toBe('#/updates/18');
    expect(screen.getByRole('button', { name: 'Stop' })).toBeTruthy();
  });

  it('reads the list once on a direct visit, then follows later changes', async () => {
    location.hash = '#/updates';
    chat.available = false;
    chat.updatesRev = '';
    let answer!: () => void;
    const pending = new Promise<void>((resolve) => answer = resolve);
    vi.mocked(chat.probe).mockReturnValue(pending);
    const list = vi.spyOn(chat, 'updates').mockResolvedValue(sample.page);
    await show([], 'loading');
    chat.updatesRev = 'initial';
    chat.available = true;
    answer();
    await screen.findByText('Garden plan');
    expect(list).toHaveBeenCalledTimes(1);
    chat.updatesRev = 'new';
    await tick();
    expect(list).toHaveBeenCalledTimes(2);
  });

  it('still reads the list when the first chat check gives no answer', async () => {
    location.hash = '#/updates';
    chat.available = false;
    const list = vi.spyOn(chat, 'updates').mockResolvedValue(sample.page);
    await show([], 'loading');
    await screen.findByText('Garden plan');
    expect(list).toHaveBeenCalledTimes(1);
  });

  it('marks up to the newest shown id and refreshes when another device reads', async () => {
    location.hash = '#/updates';
    const mark = vi.spyOn(chat, 'markRead').mockResolvedValue();
    const list = vi.spyOn(chat, 'updates').mockResolvedValue(structuredClone(sample.page));
    await show();
    expect(await screen.findByText('Unread')).toBeTruthy();
    await fireEvent.click(screen.getByRole('button', { name: 'Mark all as read' }));
    expect(mark).toHaveBeenCalledWith(sample.read_all);
    expect((await screen.findByText('Updates marked as read.')).getAttribute('role')).toBe('status');
    expect(document.activeElement).toBe(screen.getByRole('heading', { name: 'Updates' }));
    list.mockResolvedValue({ updates: [], more: false, unread: 0 });
    chat.updatesRev = 'now-read';
    expect(await screen.findByText(/Nothing yet. Reports/)).toBeTruthy();
  });

  it('shows the report on a deep link, marks it read and opens a removable question', async () => {
    location.hash = '#/updates/18';
    vi.spyOn(chat, 'report').mockResolvedValue(sample.detail);
    const read = vi.spyOn(chat, 'markRead').mockResolvedValue();
    await show();
    expect(await screen.findByText('Plant mint in a pot.')).toBeTruthy();
    expect(read).toHaveBeenCalledWith(sample.read);
    await fireEvent.click(screen.getByRole('button', { name: 'Ask about this' }));
    expect(await screen.findByText('About: Garden plan')).toBeTruthy();
    expect(document.activeElement).toBe(screen.getByRole('textbox'));
    await fireEvent.click(screen.getByRole('button', { name: 'Remove' }));
    expect(chat.about).toBeNull();
  });

  it('shows the files of background work with the views of the chat', async () => {
    location.hash = '#/updates/20';
    const call = vi.spyOn(chat as any, 'call').mockImplementation(async (path) =>
      String(path).startsWith('/updates/20') ? sample.files.own : { updates: [], more: false, unread: 0 });
    vi.spyOn(chat, 'fileStatus').mockResolvedValue(200);
    const { container } = await show();
    expect(await screen.findByText('Sent to Telegram: plan.pdf, beds.png, walk.mp4')).toBeTruthy();
    expect(call.mock.calls.some(([path]) => path === '/updates/20?files=1')).toBe(true);
    const [plan, beds, walk] = sample.files.own.parts.slice(1).map((part: { id: string }) => '/conversation/files/' + part.id);
    const saves = Array.from(container.querySelectorAll('.reader a[download]'), a => a.getAttribute('href'));
    expect(saves).toContain(plan + '?download=1');
    expect(container.querySelector('.reader .picture img')?.getAttribute('src')).toBe(beds);
    expect(container.querySelector('.reader video')?.getAttribute('src')).toBe(walk);
  });

  it('shows a file that arrives while its report is open', async () => {
    // jsdom sends this event late, and it loads the report again.
    const moved = new Promise(done => addEventListener('hashchange', done, { once: true }));
    location.hash = '#/updates/20';
    await moved;
    const now = new Date().toISOString();
    const own = { ...sample.files.own, read_at: now };
    vi.spyOn(chat, 'updates').mockResolvedValue({ updates: [], more: false, unread: 0 });
    vi.spyOn(chat, 'fileStatus').mockResolvedValue(200);
    const mark = vi.spyOn(chat, 'markRead').mockResolvedValue();
    const report = vi.spyOn(chat, 'report').mockResolvedValue({ ...own, parts: own.parts.slice(0, 1) });
    const { container } = await show();
    await screen.findByText('Sent to Telegram: plan.pdf, beds.png, walk.mp4');
    expect(container.querySelector('.reader a[download]')).toBeNull();
    report.mockResolvedValue({ ...own, read_at: null });
    chat.updatesRev = 'late-file';
    await vi.waitFor(() => expect(container.querySelector('.reader a[download]')).toBeTruthy());
    expect(mark).toHaveBeenCalledWith({ ids: [own.id] });
  });

  it('keeps the chosen filter for the page and offers Mark all only under All', async () => {
    location.hash = '#/updates';
    const newest = { ...sample.detail, id: 30, group: 'tasks' as const, title: 'Newest task' };
    const check = { ...sample.detail, id: 12, group: 'checks' as const, title: 'Wind' };
    const list = vi.spyOn(chat, 'updates').mockImplementation(async (before, _, group) => ({
      updates: group === 'checks' ? [before ? { ...check, id: 4, title: 'Rain' } : check] : [newest, check],
      more: group === 'checks' && !before, unread: 3,
    }));
    const read = vi.spyOn(chat, 'markRead').mockResolvedValue();
    await show();
    expect(await screen.findByText('Newest task')).toBeTruthy();
    await fireEvent.click(button('Checks'));
    expect(screen.queryByText('Newest task')).toBeNull();
    await fireEvent.click(await screen.findByText('Load older updates'));
    expect(await screen.findByText('Rain')).toBeTruthy();
    expect(list.mock.calls.at(-1)?.[0]).toBe(12);
    expect(list.mock.calls.at(-1)?.[2]).toBe('checks');
    expect(screen.queryByText('Mark all as read')).toBeNull();
    expect(read).not.toHaveBeenCalled();
    location.hash = '#/chat';
    expect(await screen.findByLabelText('Message')).toBeTruthy();
    location.hash = '#/updates';
    expect((await screen.findByText('Checks')).getAttribute('aria-pressed')).toBe('true');
    expect(await screen.findByText('Wind')).toBeTruthy();
    await fireEvent.click(button('All'));
    await screen.findByText('Newest task');
    await fireEvent.click(button('Mark all as read'));
    expect(read).toHaveBeenCalledWith({ up_to: 30 });
  });

  it('keeps legacy rows under All and uses warning only for a missing attention flag', async () => {
    location.hash = '#/updates';
    const row = { ...sample.detail, group: undefined, needs_look: undefined, kind: 'warning' as const };
    const list = vi.spyOn(chat, 'updates').mockResolvedValue({ updates: [row], more: false, unread: 1 });
    const read = vi.spyOn(chat, 'markRead').mockResolvedValue();
    await show();
    expect(await screen.findByText('Needs a look')).toBeTruthy();
    expect(screen.getAllByText('Garden plan')).toHaveLength(1);
    await fireEvent.click(button('Goals'));
    expect(screen.queryByText('Garden plan')).toBeNull();
    expect(screen.queryByText('Needs a look')).toBeNull();
    expect(screen.queryByText('Mark all as read')).toBeNull();
    expect(read).not.toHaveBeenCalled();
    list.mockResolvedValue({ updates: [{ ...row, needs_look: false }], more: false, unread: 1 });
    await fireEvent.click(button('All'));
    expect(await screen.findByText('Garden plan')).toBeTruthy();
    expect(screen.queryByText('Needs a look')).toBeNull();
  });

  it('puts unread or current attention items first and keeps an open row in place', async () => {
    vi.stubGlobal('matchMedia', () => ({ matches: true, addEventListener() {}, removeEventListener() {} }));
    location.hash = '#/updates';
    const old = { ...sample.detail, id: 9, title: 'Older warning', created_at: '2020-02-09T12:00:00Z', needs_look: true };
    const today = new Date().toISOString();
    const current = {
      updates: [
        { ...sample.detail, title: 'Normal', id: 26, created_at: today, needs_look: false },
        { ...old, title: 'Today warning', id: 25, created_at: today, read_at: today },
        old, { ...old, title: 'Read warning', id: 8, read_at: today },
      ], more: false, unread: 2,
    };
    const list = vi.spyOn(chat, 'updates').mockResolvedValue(current);
    vi.spyOn(chat, 'report').mockResolvedValue(old);
    vi.spyOn(chat, 'markRead').mockResolvedValue();
    const { container } = await show();
    await screen.findByText('Older warning');
    const order = () => Array.from(container.querySelectorAll('.updates .entry .title'), e => e.textContent);
    expect(order()).toEqual(['Today warning', 'Older warning', 'Normal', 'Read warning']);
    location.hash = '#/updates/9';
    await screen.findByText('Plant mint in a pot.');
    expect(list).toHaveBeenCalledTimes(1);
    list.mockResolvedValue({
      ...current,
      updates: [
        { ...old, id: 27, title: 'New warning' },
        ...current.updates.map(row => row.id === 9 ? { ...old, read_at: today } : row),
      ],
    });
    chat.updatesRev = 'new-warning';
    await screen.findByText('New warning');
    expect(order()).toEqual(['New warning', 'Today warning', 'Older warning', 'Normal', 'Read warning']);
    expect(container.querySelector('.entry[aria-current="true"]')?.textContent).toContain('Older warning');
    expect(document.activeElement?.textContent).toBe('Older warning');
  });

  it('keeps the last visible row when an arrival moves it onto the next page', async () => {
    vi.stubGlobal('matchMedia', () => ({ matches: true, addEventListener() {}, removeEventListener() {} }));
    location.hash = '#/updates/18';
    const old = { ...sample.detail, read_at: new Date().toISOString() };
    vi.spyOn(chat, 'report').mockResolvedValue(old);
    const list = vi.spyOn(chat, 'updates').mockResolvedValue({ updates: [old], more: false, unread: 0 });
    const { container } = await show();
    await screen.findByText('Plant mint in a pot.');
    list.mockResolvedValueOnce({ updates: [{ ...old, id: 19, title: 'Another plan' }], more: true, unread: 0 });
    chat.updatesRev = 'arrival';
    await screen.findByText('Another plan');
    expect(list.mock.calls.at(-1)?.[0]).toBe(19);
    expect(container.querySelector('.entry[aria-current="true"]')?.textContent).toContain('Garden plan');
  });

  it('explains why Mark all is unavailable until the list loads', async () => {
    location.hash = '#/updates';
    chat.unread = 1;
    vi.spyOn(chat, 'updates').mockRejectedValueOnce(new Error()).mockResolvedValue(sample.page);
    const mark = vi.spyOn(chat, 'markRead').mockResolvedValue();
    await show();
    expect(await screen.findByText(/Load the list before marking all as read/)).toBeTruthy();
    expect(button('Mark all as read').hasAttribute('disabled')).toBe(true);
    await fireEvent.click(button('Try again.'));
    await screen.findByText('Garden plan');
    await fireEvent.click(button('Mark all as read'));
    expect(mark).toHaveBeenCalledWith(sample.read_all);
  });

  it('can recover a failed page and load older updates', async () => {
    location.hash = '#/updates';
    const list = vi.spyOn(chat, 'updates').mockRejectedValueOnce(new Error())
      .mockResolvedValueOnce({ ...sample.page, more: true })
      .mockResolvedValueOnce({ ...sample.page, updates: [{ ...sample.detail, title: 'A second plan', id: 16 }] });
    await show();
    await fireEvent.click(await screen.findByRole('button', { name: 'Try again.' }));
    await fireEvent.click(await screen.findByRole('button', { name: 'Load older updates' }));
    expect(await screen.findByText('A second plan')).toBeTruthy();
    expect(list.mock.calls.at(-1)?.[0]).toBe(18);
  });
});

describe('next steps under the newest reply', () => {
  const { message: reply, press } = fixture('next-steps.json');
  const { parts, next } = reply;
  const offered = (over: Partial<Message> = {}) => message({ id: press.next.message, parts, next, ...over });
  const steps = () => screen.queryByRole('group', { name: 'Next steps' });

  it('are buttons with the words of the server, and a press keeps the draft', async () => {
    const take = vi.spyOn(chat, 'takeStep').mockResolvedValue();
    const send = vi.spyOn(chat, 'send');
    const { container } = await show([message({ parts, next }), offered()]);
    expect(screen.getAllByRole('group', { name: 'Next steps' })).toHaveLength(1);
    expect(container.querySelectorAll('.reply')[1].contains(steps())).toBe(true);
    expect([...steps()!.querySelectorAll('button')].map((b) => b.textContent)).toEqual(next);
    await type('My own words');
    await fireEvent.click(button(next[0]));
    expect(take).toHaveBeenCalledExactlyOnceWith(press.next.message, press.next.text);
    expect(button(next[1]).hasAttribute('disabled')).toBe(true);
    await fireEvent.click(button(next[0]));
    expect(take).toHaveBeenCalledTimes(1);
    expect(send).not.toHaveBeenCalled();
    expect(field().value).toBe('My own words');
  });

  it.each<[string, () => Message[]]>([
    ['the reply still runs', () => [offered({ status: 'running', activity: { state: 'writing' } })]],
    ['it was stopped', () => [offered({ status: 'stopped' })]],
    ['the owner wrote again', () => [offered(), message({ role: 'user' })]],
    ['a result came after it', () => [offered(), message({ role: 'result', parts: [{ type: 'text', text: 'Done', update: 3 }] })]],
    ['a new chat began', () => [offered(), message({ role: 'new', parts: [] })]],
    ['it asks a question', () => [offered({ parts: [...parts, fixture('cards.json')[0].part] })]],
    ['it waits for a yes', () => [offered({ parts: [...parts, surface({ kind: 'approval_gate' })] })]],
    ['it offers none', () => [offered({ next: [] })]],
    ['the server is older', () => [offered({ next: undefined })]],
  ])('are not there when %s', async (_why, messages) => {
    await show(messages());
    expect(steps()).toBeNull();
  });

  it('are there beside an app, and go while a message is on its way', async () => {
    await show([offered({ parts: [...parts, surface()] })]);
    expect(steps()).toBeTruthy();
    chat.pending.push({ clientId: 'c', text: 'x', at: Date.now(), state: 'sending', final: false, error: '' });
    await tick();
    expect(steps()).toBeNull();
  });

  it('take no tap in the first half second', async () => {
    const take = vi.spyOn(chat, 'takeStep').mockResolvedValue();
    await show([offered({ status: 'running', activity: { state: 'writing' } })]);
    chat.messages = [offered()];
    await tick();
    clock += 499;
    await fireEvent.click(button(next[0]));
    expect(take).not.toHaveBeenCalled();
    clock += 1;
    await fireEvent.click(button(next[0]));
    expect(take).toHaveBeenCalledTimes(1);
  });

  it.each([['', next[0]], ['My own words', `My own words\n${next[0]}`]])(
    'give the words of a step that is no longer open to the field, after the draft "%s"', async (draft, expected) => {
      vi.spyOn(chat, 'takeStep').mockRejectedValue({ status: 409, body: { error: { code: 'STEP_GONE', message: 'No longer open.' } } });
      const send = vi.spyOn(chat, 'send').mockImplementation(() => {});
      await show([offered()]);
      await type(draft);
      await fireEvent.click(button(next[0]));
      expect((await screen.findByRole('alert')).textContent).toBe('No longer open.');
      expect(steps()!.querySelector('button')).toBeNull();
      expect(field().value).toBe(expected);
      expect(document.activeElement).toBe(field());
      expect(send).not.toHaveBeenCalled();
      await fireEvent.click(button('Send'));
      expect(send).toHaveBeenCalledExactlyOnceWith(expected);
    },
  );

  it('say why a press did not go through, and stay only when another can', async () => {
    const take = vi.spyOn(chat, 'takeStep').mockRejectedValueOnce(new Error('gone'))
      .mockRejectedValueOnce({ status: 409, body: { error: { code: 'STEP_TAKEN', message: 'Already chosen.' } } });
    await show([offered()]);
    await fireEvent.click(button(next[0]));
    expect((await screen.findByRole('alert')).textContent).toBe('No answer. Try again.');
    await fireEvent.click(button(next[0]));
    expect(await screen.findByText('Already chosen.')).toBeTruthy();
    expect(field().value).toBe('');
    expect(steps()!.querySelector('button')).toBeNull();
    expect(take).toHaveBeenCalledTimes(2);
  });
});

describe('a quick question inside a reply', () => {
  const [pick, form] = fixture('cards.json');

  it('names the question before its title and keeps the offered choices in order', async () => {
    await show([message({ parts: [pick.part] })]);
    const question = screen.getByRole('form', { name: 'Quick question: ' + pick.part.title });
    expect(question.firstElementChild?.textContent).toBe('Quick question');
    expect([...question.querySelectorAll('button')].map(b => b.textContent)).toEqual(['Tuesday', 'Thursday']);
  });

  it('keeps the still sign and the draft about a report separate from a card answer', async () => {
    location.hash = '#/updates/18';
    vi.spyOn(chat, 'report').mockResolvedValue(fixture('updates.json').detail);
    vi.spyOn(chat, 'markRead').mockResolvedValue();
    const send = vi.spyOn(chat, 'answerCard').mockResolvedValue();
    const { container } = await show([message({ id: 3, parts: [pick.part] })]);
    await fireEvent.click(await screen.findByRole('button', { name: 'Ask about this' }));
    expect(await screen.findByText('About: Garden plan')).toBeTruthy();
    expect(container.querySelector('.reply svg.still')).toBeTruthy();
    await type('Which pot?');
    await fireEvent.click(button('Tuesday'));
    expect(send).toHaveBeenCalledWith(pick.request.card);
    expect(await screen.findByText('Answered: Tuesday')).toBeTruthy();
    expect(chat.about?.title).toBe('Garden plan');
    expect(field().value).toBe('Which pot?');
  });

  it.each([429, 503])('waits once, keeps all fields on %i and sends only positions', async (status) => {
    let fail!: (reason: unknown) => void;
    const post = vi.spyOn(chat, 'answerCard').mockImplementationOnce(() => new Promise((_, reject) => (fail = reject)))
      .mockResolvedValue(undefined);
    await show([message({ id: 4, parts: [form.part] })]);
    const place = screen.getByLabelText('Place') as HTMLInputElement;
    expect(place.value).toBe('River park');
    expect((screen.getByLabelText('Budget') as HTMLSelectElement).value).toBe('1');
    await fireEvent.input(place, { target: { value: 'Lake park' } });
    await fireEvent.input(screen.getByLabelText('Date'), { target: { value: '2035-06-10' } });
    await fireEvent.change(screen.getByLabelText('Budget'), { target: { value: '0' } });
    await fireEvent.click(screen.getByLabelText('Tea'));
    await fireEvent.click(button('Make a plan'));
    expect(post).toHaveBeenCalledWith(form.request.card);
    expect(button('Suggest alternatives').hasAttribute('disabled')).toBe(true);
    fail({ status, body: { error: { message: 'Try again.' } } });
    expect(await screen.findByRole('alert')).toBeTruthy();
    chat.messages[0] = message({ id: 4, parts: [structuredClone(form.part)] });
    await tick();
    expect(place.value).toBe('Lake park');
    await fireEvent.click(button('Make a plan'));
    expect(post).toHaveBeenLastCalledWith(form.request.card);
    expect(await screen.findByText('Answered: Make a plan')).toBeTruthy();
  });

  it('treats markup literally and notices an answer on another device from just the next page', async () => {
    const { container } = await show([message({ parts: [{ ...pick.part, title: '<img src=x>' }] })]);
    expect(screen.getByText('<img src=x>')).toBeTruthy();
    expect(container.querySelector('form img')).toBeNull();
    chat.messages.push(message({ role: 'user', client_id: 'card:' + pick.part.id,
      parts: [{ type: 'text', text: pick.words, answer: 'Tuesday' }] }));
    await tick();
    expect(screen.getByText('Answered: Tuesday')).toBeTruthy();
    expect(screen.queryByRole('button', { name: 'Thursday' })).toBeNull();
    expect(container.querySelector('.reply svg.still')).toBeNull();
  });

  it.each([['closed', 'No longer open'], ['answered', 'Answered: Tuesday']])(
    'keeps the question above its %s status when it is the whole reply', async (state, line) => {
      const { container } = await show([message({ parts: [{ ...pick.part, state, answer: state === 'answered' ? 'Tuesday' : undefined }] })]);
      const status = container.querySelector('.reply [role="status"]')!;
      expect(status.textContent).toBe(line);
      expect(status.previousElementSibling?.textContent).toBe(pick.part.title);
      expect(screen.queryByText('Quick question')).toBeNull();
      expect(container.querySelector('.reply form')).toBeNull();
    },
  );

  it('closes on the clock while the page stays open', async () => {
    vi.useFakeTimers();
    try {
      await show([message({ parts: [{ ...pick.part, open_until: new Date(Date.now() + 1000).toISOString() }] })]);
      expect(button('Tuesday')).toBeTruthy();
      await vi.advanceTimersByTimeAsync(1000);
      await tick();
      expect(screen.getByText('No longer open')).toBeTruthy();
    } finally {
      vi.useRealTimers();
    }
  });

  it.each([['CARD_CLOSED', 'No longer open'], ['CARD_ANSWERED', 'Answered: on another device']])(
    'honours %s even before the next page arrives', async (code, line) => {
      vi.spyOn(chat, 'answerCard').mockRejectedValue({ status: 409, body: { error: { code } } });
      await show([message({ parts: [pick.part] })]);
      await fireEvent.click(button('Tuesday'));
      expect(await screen.findByText(line)).toBeTruthy();
    },
  );
});

describe('web media in the reply', () => {
  const examples = fixture('web-media.json');
  for (const { part, host, src } of examples) {
    it('names only the destination and waits before loading ' + part.title, async () => {
      const { container } = await show([message({ parts: [part] })]);
      expect(screen.getByText(part.title)).toBeTruthy();
      expect(container.querySelector('.reply :is(iframe, video)')).toBeNull();
      const image = container.querySelector('.reply img');
      if (host === 'www.youtube-nocookie.com' || host === 'player.vimeo.com') {
        expect(image?.getAttribute('src')).toMatch(/^\/companion\/previews\/(youtube|vimeo)-/);
        expect(image?.getAttribute('loading')).toBe('lazy');
      } else {
        expect(image).toBeNull();
      }
      if (host) {
        const site = host === 'www.youtube-nocookie.com' ? 'YouTube' : host === 'player.vimeo.com' ? 'Vimeo' : host;
        const action = part.kind === 'video' ? 'Play video' : 'Show picture';
        await fireEvent.click(button(`${action} from ${site}: ${part.title}`));
        const element = container.querySelector('.reply :is(img, iframe, video)')!;
        expect(element.getAttribute('src')).toBe(src);
        if (part.kind === 'picture') {
          const modal = container.querySelector('dialog')!;
          modal.showModal = () => modal.setAttribute('open', '');
          await fireEvent.load(element);
          expect(screen.getByRole('dialog', { name: part.title })).toBe(modal);
          await fireEvent.error(element);
        } else if (src.includes('youtube-nocookie') || src.includes('vimeo')) {
          expect(element.tagName).toBe('IFRAME');
          expect(element.getAttribute('sandbox')).toBe('allow-scripts allow-same-origin allow-presentation allow-popups allow-popups-to-escape-sandbox');
          expect(element.getAttribute('allow')).toBe('encrypted-media; picture-in-picture; fullscreen');
          expect(element.getAttribute('referrerpolicy')).toBe('strict-origin-when-cross-origin');
          expect(element.getAttribute('loading')).toBe('lazy');
          expect(element.hasAttribute('allowfullscreen')).toBe(true);
          return;
        } else {
          expect(element.tagName).toBe('VIDEO');
          expect(element.hasAttribute('controls')).toBe(true);
          expect(element.hasAttribute('playsinline')).toBe(true);
          await fireEvent.error(element);
        }
      }
      const link = screen.getByRole('link', { name: 'Open ' + part.site });
      expect(link.getAttribute('href')).toBe(part.url);
      expect(link.getAttribute('target')).toBe('_blank');
      expect(link.getAttribute('rel')).toBe('noopener noreferrer');
    });
  }

  const preview = { key: 'picture-' + 'b'.repeat(32), width: 720, height: 480 };
  it('opens the stored picture in the viewer and links to the original', async () => {
    const part = { ...examples[0].part, preview };
    const { container } = await show([message({ parts: [part] })]);
    const src = '/companion/previews/' + preview.key;
    const opener = button(part.title);
    expect(opener.querySelector('img')?.getAttribute('src')).toBe(src);
    expect(screen.getByRole('link', { name: 'Open ' + part.site }).getAttribute('href')).toBe(part.url);
    const modal = container.querySelector('dialog')!;
    modal.showModal = () => modal.setAttribute('open', '');
    await fireEvent.click(opener);
    expect(modal.querySelector('img')?.getAttribute('src')).toBe(src);
  });

  it('keeps missing and invalid previews behind the original picture button', async () => {
    const part = { ...examples[0].part, preview };
    const { container } = await show([message({ parts: [part, { ...part, preview: { ...preview, key: '../bad' } }] })]);
    expect(container.querySelectorAll('.reply img')).toHaveLength(1);
    await fireEvent.error(container.querySelector('.reply img')!);
    expect(container.querySelector('.reply img')).toBeNull();
    expect(screen.getAllByRole('button', { name: 'Show picture from ' + part.site + ': ' + part.title })).toHaveLength(2);
  });

  it('requires separate presses even for the same address, and again on reload', async () => {
    const { part } = examples[1];
    const row = message({ parts: [part, part] });
    const { container, unmount } = await show([row]);
    const gates = () => screen.getAllByRole('button', { name: `Play video from YouTube: ${part.title}` });
    expect(gates()).toHaveLength(2);
    await fireEvent.click(gates()[0]);
    expect(gates()).toHaveLength(1);
    expect(container.querySelectorAll('iframe')).toHaveLength(1);
    unmount();
    await show([row]);
    expect(gates()).toHaveLength(2);
  });

  it('never turns an unsafe scheme into a link or image', async () => {
    const { container } = await show([message({ parts: [{ ...examples[0].part, url: 'javascript:void(0)' }] })]);
    expect(container.querySelector('.reply :is(a, img, iframe, video)')).toBeNull();
  });
});

describe('Earlier', () => {
  const entry = { first: 5, session: 'past', title: 'Where to walk', at: '2026-03-05T18:30:00Z', messages: 2, telegram: true };
  const page = (messages: Message[]) => ({ messages, more: false, rev: 'previous', reset: false });

  it('shows an empty chat after New chat with the draft, waiting message and attachment intact', async () => {
    const { container } = await show([message()]);
    await type('draft');
    const file = new File(['abc'], 'notes.txt', { type: 'text/plain' });
    const saved: FilePart = { type: 'file', media_type: 'text/plain', size: 3, name: file.name, id: 'one', width: null, height: null };
    vi.spyOn(chat, 'upload').mockResolvedValue(saved);
    await fireEvent.change(container.querySelector('input[type=file]')!, { target: { files: [file] } });
    chat.messages = [message({ role: 'new', parts: [] })];
    await tick();
    expect(screen.getByText(/No messages yet/)).toBeTruthy();
    expect(container.querySelector('.list')!.textContent?.trim()).toBe('');
    chat.pending = [{ clientId: 'wait', text: 'Waiting here', at: 1, state: 'failed', final: false, error: '' }];
    chat.messages = [message({ origin: 'telegram', role: 'user' })];
    await tick();
    expect(field().value).toBe('draft');
    expect(screen.getByText('Waiting here')).toBeTruthy();
    expect(screen.getByText('notes.txt')).toBeTruthy();
    vi.spyOn(chat, 'earlier').mockResolvedValue({ conversations: [], more: false });
    await fireEvent.click(button('Earlier'));
    expect(await screen.findByText('No earlier conversations yet.')).toBeTruthy();
    await fireEvent.click(screen.getByText('Back to chat'));
    expect(await screen.findByText('notes.txt')).toBeTruthy();
    expect(field().value).toBe('draft');
  });

  it.each([1280, 1600])('keeps the full Earlier reader and overlays its details at %i', async (width) => {
    vi.stubGlobal('innerWidth', width);
    vi.stubGlobal('matchMedia', () => ({ matches: true, addEventListener() {}, removeEventListener() {} }));
    vi.spyOn(chat, 'earlier').mockResolvedValue({ conversations: [entry], more: false });
    vi.spyOn(chat, 'conversation').mockResolvedValue(page([message({ steps: replies[0].steps })]));
    history.replaceState(null, '', '#/chat/earlier/past');
    const { container } = await show();
    await fireEvent.click(await screen.findByRole('button', { name: 'Details' }));
    expect(container.querySelector('.shell.history')?.classList.contains('roomy')).toBe(false);
    expect(screen.getByRole('dialog', { name: 'What Nous did' })).toBeTruthy();
    expect(container.querySelector('.beside')).toBeNull();
  });

  it('uses browser Back and never offers chat actions or card answers in a past session', async () => {
    vi.spyOn(chat, 'earlier').mockResolvedValue({ conversations: [entry], more: false });
    const past = message({ steps: replies[0].steps, parts: [
      { type: 'text', text: 'Take the shaded path.' },
      { type: 'card', state: 'open', title: 'Which day?', id: 'date' },
      surface({ kind: 'approval_gate', title: 'Approve plan' }),
    ] });
    vi.spyOn(chat, 'conversation').mockResolvedValue(page([past, running()]));
    const { container } = await show([message()]);
    await type('tomorrow');
    await fireEvent.click(button('Earlier'));
    await fireEvent.click(await screen.findByText(entry.title));
    expect(await screen.findByText('Not answered')).toBeTruthy();
    expect(screen.getByRole('link', { name: 'Open in Cards' }).getAttribute('href')).toMatch(/^#\/s\//);
    expect(button('Copy reply')).toBeTruthy();
    expect(container.querySelector('textarea, form:not([role=search]), .composer')).toBeNull();
    expect(screen.queryByText('Stop')).toBeNull();
    const details = button('Details');
    await fireEvent.click(details);
    expect(screen.getByText('What Nous did')).toBeTruthy();
    history.back();
    await vi.waitFor(() => expect(screen.queryByText('What Nous did')).toBeNull());
    expect(location.hash).toBe('#/chat/earlier/past');
    expect(document.activeElement).toBe(details);
    history.back();
    await vi.waitFor(() => expect(location.hash).toBe('#/chat/earlier'));
    await vi.waitFor(() => expect(screen.queryByText('Not answered')).toBeNull());
    history.back();
    expect(await screen.findByLabelText('Message')).toBeTruthy();
    expect(field().value).toBe('tomorrow');
  });

  it('stops the previous reply by its own id and keeps the draft when it ends', async () => {
    const stop = vi.spyOn(chat, 'stop').mockResolvedValue(true);
    chat.previous = [{ id: 51, session: 'past', telegram: false }];
    const { container } = await show([message({ role: 'new', origin: 'telegram', parts: [] })]);
    await type('still typing');
    expect(screen.getByText('Nous is still answering in the previous conversation.')).toBeTruthy();
    expect(container.querySelector('.reply')).toBeNull();
    expect(screen.getByRole('link', { name: 'Show' }).getAttribute('href')).toBe('#/chat/earlier/past');
    await fireEvent.click(button('Stop'));
    expect(stop).toHaveBeenCalledWith(51);
    expect(screen.getByText(/still answering/)).toBeTruthy();
    chat.previous = [];
    await tick();
    expect(screen.queryByText(/still answering/)).toBeNull();
    expect(field().value).toBe('still typing');
  });

  it('shows an earlier Telegram reply without offering a Stop the server would refuse', async () => {
    chat.previous = [{ id: 52, session: 'past', telegram: true }];
    vi.spyOn(chat, 'earlier').mockResolvedValue({ conversations: [entry], more: false });
    const read = vi.spyOn(chat, 'conversation').mockResolvedValue(page([running()]));
    await show();
    expect(screen.getByText(/previous conversation\. This reply is for Telegram/)).toBeTruthy();
    expect(screen.queryByText('Stop')).toBeNull();
    await fireEvent.click(screen.getByRole('link', { name: 'Show' }));
    await vi.waitFor(() => expect(read).toHaveBeenCalledWith('past', expect.any(AbortSignal), undefined));
  });

  it('retries offline reads and pages only within the chosen session', async () => {
    const earliest = message({ role: 'user' });
    const latest = message();
    const list = vi.spyOn(chat, 'earlier')
      .mockRejectedValueOnce(new Error('offline'))
      .mockResolvedValueOnce({ conversations: [entry], more: true })
      .mockResolvedValueOnce({ conversations: [], more: false });
    const read = vi.spyOn(chat, 'conversation')
      .mockRejectedValueOnce(new Error('offline'))
      .mockResolvedValueOnce({ ...page([latest]), more: true })
      .mockResolvedValueOnce(page([earliest]));
    const current = message();
    await show([current]);
    await fireEvent.click(button('Earlier'));
    await fireEvent.click(await screen.findByText('Try again'));
    await fireEvent.click(await screen.findByText('Show more'));
    expect(list.mock.calls[2][0].get('before')).toBe(String(entry.first));
    await fireEvent.click(screen.getByText(entry.title));
    await fireEvent.click(await screen.findByText('Try again'));
    await fireEvent.click(await screen.findByText('Show older messages'));
    expect(read.mock.calls[2]).toEqual(['past', expect.any(AbortSignal), latest.id]);
    expect(screen.getByRole('list', { name: 'Messages' }).textContent).toContain(earliest.parts[0].text);
    expect(chat.messages).toEqual([current]);
  });

  it('ignores a stale list after choosing a day', async () => {
    let finish!: (page: { conversations: (typeof entry)[]; more: boolean }) => void;
    const list = vi.spyOn(chat, 'earlier')
      .mockImplementationOnce(() => new Promise(resolve => finish = resolve))
      .mockResolvedValueOnce({ conversations: [], more: false });
    await show();
    await fireEvent.click(button('Earlier'));
    await fireEvent.click(await screen.findByText('Yesterday'));
    expect(list.mock.calls[0][1].aborted).toBe(true);
    const params = list.mock.calls[1][0];
    expect(params.get('from')).toBe(params.get('to'));
    finish({ conversations: [entry], more: false });
    await tick();
    expect(await screen.findByText('No conversations on these days.')).toBeTruthy();
    expect(screen.queryByText(entry.title)).toBeNull();
  });

  it('selects a range on the keyboard, skips empty days and clears it', async () => {
    const earlier = vi.spyOn(chat, 'earlier').mockResolvedValue({ conversations: [], more: false });
    vi.spyOn(chat, 'days').mockImplementation(async (_tz, month) => ({ days: { [month + '-05']: 1, [month + '-08']: 2 } }));
    await show();
    await fireEvent.click(button('Earlier'));
    await fireEvent.click(await screen.findByRole('button', { name: 'Choose dates' }));
    const first = await screen.findByRole('button', { name: /, 1 conversation$/ });
    expect((screen.getByText('6') as HTMLButtonElement).disabled).toBe(true);
    first.focus();
    await fireEvent.click(first);
    await fireEvent.keyDown(first, { key: 'ArrowRight' });
    const end = screen.getByRole('button', { name: /, 2 conversations$/ });
    expect(document.activeElement).toBe(end);
    await fireEvent.click(end);
    await fireEvent.click(button('Show conversations'));
    expect(earlier.mock.calls.at(-1)![0].get('from')).toMatch(/-05$/);
    expect(earlier.mock.calls.at(-1)![0].get('to')).toMatch(/-08$/);
    expect(await screen.findByText('No conversations on these days.')).toBeTruthy();
    await fireEvent.click(button('Show all'));
    expect(earlier.mock.calls.at(-1)![0].has('from')).toBe(false);
  });
});

describe('Search messages in Earlier', () => {
  const [text, images, none, partial] = fixture('search.json');
  const empty = { conversations: [], more: false };
  const box = () => screen.getByRole('searchbox', { name: 'Search messages' }) as HTMLInputElement;
  async function start(q: string) {
    vi.spyOn(chat, 'earlier').mockResolvedValue(empty);
    history.replaceState(null, '', '#/chat/earlier');
    const view = await show();
    await fireEvent.input(box(), { target: { value: q } });
    await fireEvent.click(button('Search'));
    return view;
  }

  it('opens a current message beyond page one, marks it until scroll and returns to the same result', async () => {
    const search = vi.spyOn(chat, 'search').mockResolvedValue(text.response);
    const read = vi.spyOn(chat, 'conversation')
      .mockResolvedValueOnce({ messages: [message({ id: 19 })], more: true, rev: 'a', reset: false })
      .mockResolvedValueOnce({ messages: [message(text.messages[2])], more: false, rev: 'a', reset: false });
    chat.unread = 7;
    const { container } = await start(text.request.q);
    expect(box().autocomplete).toBe('off');
    expect(box().getAttribute('enterkeyhint')).toBe('search');
    expect(search).toHaveBeenCalledWith(text.request.q, undefined, 20, expect.any(AbortSignal));
    const row = await screen.findByRole('link', { name: /You.*Current conversation.*peas/ });
    expect(row.querySelector('strong')?.textContent).toBe('peas');
    expect(row.getAttribute('href')).toBe('#/chat/earlier/kitchen/message/15');
    const list = container.querySelector('.index')!;
    list.scrollTop = 127;
    await fireEvent.click(row);
    await screen.findByRole('heading', { name: 'Current conversation' });
    await vi.waitFor(() => expect(container.querySelector('[data-found]')).toBeTruthy());
    expect(read.mock.calls.map(([s, , b]) => [s, b])).toEqual([['kitchen', undefined], ['kitchen', 19]]);
    expect(document.activeElement).toBe(container.querySelector('li[data-found]'));
    const reader = container.querySelector('.reader')!;
    reader.scrollTop = 80;
    await fireEvent.scroll(reader);
    expect(container.querySelector('[data-found]')).toBeNull();
    history.back();
    await vi.waitFor(() => expect(document.activeElement).toBe(row));
    expect(list.scrollTop).toBe(127);
    expect(box().value).toBe(text.request.q);
    expect(chat.unread).toBe(7);
    expect(chat.messages).toEqual([]);
    expect(search).toHaveBeenCalledTimes(1);
    expect(JSON.stringify([sessionStorage, localStorage])).not.toContain(text.request.q);
  });

  it('keeps the opened hit and continues the submitted search while another phrase is being typed', async () => {
    const search = vi.spyOn(chat, 'search');
    for (let i = 0; i < 4; i++) {
      search.mockResolvedValueOnce({ ...text.response, hits: i ? [] : text.response.hits, before: 10 - i });
    }
    search.mockResolvedValue(none.response);
    vi.spyOn(chat, 'conversation').mockResolvedValue({
      messages: [message(text.messages[2])], more: false, rev: 'a', reset: false,
    });
    const { container } = await start('peas');
    await screen.findByText('2 messages found so far for "peas".');
    const row = screen.getByRole('link', { name: /You.*peas/ });
    await fireEvent.click(row);
    await vi.waitFor(() => expect(container.querySelector('li[data-found]')).toBeTruthy());
    const opened = container.querySelector('li[data-found]');
    await fireEvent.input(box(), { target: { value: 'beans' } });
    expect(row.isConnected).toBe(true);
    expect(screen.getByText('2 messages found so far for "peas".')).toBeTruthy();
    expect(container.querySelector('li[data-found]')).toBe(opened);
    await fireEvent.click(button('Show older'));
    expect(search.mock.calls.at(-1)?.slice(0, 2)).toEqual(['peas', 7]);
    await screen.findByText('2 messages found for "peas".');
    expect(container.querySelector('li[data-found]')).toBe(opened);
    await fireEvent.click(button('Search'));
    await screen.findByText('No messages found for "beans".');
    expect(search.mock.calls.at(-1)?.slice(0, 2)).toEqual(['beans', undefined]);
    await vi.waitFor(() => expect(container.querySelector('.reader li')).toBeNull());
  });

  it('reports the displayed count as partial until the last page', async () => {
    const hits = Array.from({ length: 20 }, (_, i) => ({ ...text.response.hits[0], id: 40 - i }));
    vi.spyOn(chat, 'search').mockResolvedValueOnce({ ...text.response, hits, before: 21 })
      .mockResolvedValueOnce(none.response);
    await start('peas');
    await screen.findByText('20 messages found so far for "peas".');
    await fireEvent.click(button('Show older'));
    await screen.findByText('20 messages found for "peas".');
    expect(screen.queryByText('Show older')).toBeNull();
  });

  it('caps each press, follows the exclusive cursor, keeps earlier hits on failure and retries', async () => {
    const search = vi.spyOn(chat, 'search');
    for (let i = 0; i < 4; i++) search.mockResolvedValueOnce({ ...partial.response, before: 44 - i });
    search.mockResolvedValueOnce({ ...images.response, before: 21 }).mockRejectedValueOnce(new Error('lost'))
      .mockResolvedValueOnce(none.response);
    await start('map');
    await screen.findByText(/^Nothing found for "map" back to /);
    expect(search).toHaveBeenCalledTimes(4);
    expect(screen.queryByText(/No messages found/)).toBeNull();
    button('Show older').focus();
    await fireEvent.click(button('Show older'));
    await screen.findByText('Could not search for "map".');
    await vi.waitFor(() => expect(document.activeElement).toBe(screen.getByRole('link', { name: /Caption:.*Straße/ })));
    expect(search.mock.calls.slice(4).map(([, before, limit]) => [before, limit])).toEqual([[41, 20], [21, 18]]);
    expect(screen.getByRole('link', { name: /Caption:.*Straße/ })).toBeTruthy();
    expect(screen.getByRole('link', { name: /File:.*Straße/ })).toBeTruthy();
    await fireEvent.click(button('Try again'));
    expect(await screen.findByText('2 messages found for "map".')).toBeTruthy();
    expect(screen.queryByText('Show older')).toBeNull();
  });

  it('ignores obsolete answers, reports a final miss and restores date browsing on Clear', async () => {
    let release!: (value: typeof text.response) => void;
    const search = vi.spyOn(chat, 'search').mockReturnValueOnce(new Promise(resolve => release = resolve))
      .mockResolvedValueOnce(none.response);
    await start('peas');
    expect(screen.getByText('Searching…')).toBeTruthy();
    await fireEvent.input(box(), { target: { value: 'hidden' } });
    expect(search.mock.calls[0][3].aborted).toBe(false);
    await fireEvent.submit(screen.getByRole('search'));
    expect(search.mock.calls[0][3].aborted).toBe(true);
    release(text.response);
    await screen.findByText('No messages found for "hidden".');
    expect(screen.queryByText('peas')).toBeNull();
    await fireEvent.click(button('Clear'));
    expect(document.activeElement).toBe(box());
    expect(box().value).toBe('');
    expect(button('Choose dates')).toBeTruthy();
  });

  it('goes back to the conversations when the field is emptied, and not while other words are typed', async () => {
    vi.spyOn(chat, 'search').mockResolvedValue({ ...text.response, before: null });
    vi.spyOn(chat, 'conversation').mockResolvedValue({ messages: [message(text.messages[2])], more: false, rev: 'a', reset: false });
    await start('peas');
    await fireEvent.click(await screen.findByRole('link', { name: /You.*peas/ }));
    box().focus();
    await fireEvent.input(box(), { target: { value: 'p' } });
    expect(screen.getByText('2 messages found for "peas".')).toBeTruthy();
    await fireEvent.input(box(), { target: { value: '' } });
    expect(button('Choose dates')).toBeTruthy();
    expect(screen.queryByText(/messages found/)).toBeNull();
    expect(screen.queryByRole('button', { name: 'Clear' })).toBeNull();
    expect(location.hash).toBe('#/chat/earlier');
    expect(document.activeElement).toBe(box());
  });

  it('does not present a different message as a missing hit', async () => {
    vi.spyOn(chat, 'search').mockResolvedValue(text.response);
    vi.spyOn(chat, 'conversation').mockResolvedValue({ messages: [message({ id: 10 })], more: true, rev: 'a', reset: false });
    await start('peas');
    await fireEvent.click(await screen.findByRole('link', { name: /Nous.*Peas/ }));
    expect(await screen.findByText('This message is no longer available.')).toBeTruthy();
    expect(screen.queryByText('text 10')).toBeNull();
  });
});

it.each([403, 404])('drops Earlier search on a %i refusal without waiting for the live poll', async status => {
  vi.spyOn(chat, 'earlier').mockResolvedValue({ conversations: [], more: false });
  vi.stubGlobal('fetch', vi.fn(async () => Response.json({ error: { code: 'CHAT_OFF' } }, { status })));
  history.replaceState(null, '', '#/chat/earlier');
  await show();
  await fireEvent.input(screen.getByRole('searchbox'), { target: { value: 'garden' } });
  await fireEvent.click(button('Search'));
  await vi.waitFor(() => expect(screen.queryByRole('searchbox')).toBeNull());
  expect(chat.status).toBe(status === 403 ? 'signin' : 'off');
});

it('uses ordinary approval actions for both page choices and shows the server reply', async () => {
  const surfaceId = 'nous:escalation:approval_gate:abc';
  const post = vi.spyOn(transport, 'postAction').mockResolvedValue({ ok: true, message: 'Sent to chat' });
  const buttonFor = (id: string, text: string) => [
    { id, component: 'Button', child: id + 'label', action: { event: { name: 'approval.choose', context: { optionId: id } } } },
    { id: id + 'label', component: 'Text', text },
  ];
  store.apply(null, { version: 'v1.0', createSurface: {
    surfaceId, catalogId: 'nous-core', metadata: { extensions: { com_nous_nonce: 'n' } },
    components: [{ id: 'root', component: 'Column', children: ['card', 'open'] },
      ...buttonFor('card', 'Use a card instead'), ...buttonFor('open', 'Open page')],
    dataModel: {},
  } } as never);
  const reply = message({ parts: [surface({ surface_id: surfaceId, kind: 'approval_gate' })] });
  await show([reply]);
  await fireEvent.click(button('Use a card instead'));
  expect(post).toHaveBeenCalledWith(surfaceId, 'approval.choose', 'card', { optionId: 'card' });
  expect(store.pageNotice).toBe('Sent to chat');
  await fireEvent.click(button('Open page'));
  expect(post).toHaveBeenCalledWith(surfaceId, 'approval.choose', 'open', { optionId: 'open' });
  expect(post).toHaveBeenCalledTimes(2);
});
