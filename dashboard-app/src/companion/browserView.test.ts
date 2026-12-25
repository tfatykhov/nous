import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen, within } from '@testing-library/svelte';
import { tick } from 'svelte';
import { chat, type Message, type Step } from './talk.svelte';
import Companion from './Companion.svelte';
import { store } from './store.svelte';
import { transport } from './transport';

// What Nous sees in its browser: small under the step or beside the chat, large on a press, and kept with the step.

const RUN = '0123456789ab';
const LATER = 'ba9876543210';
const url = (n: number, run = RUN) => `/conversation/views/${run}/${n}`;
const browser = (over: Partial<Step> = {}): Step =>
  ({ kind: 'browser', label: 'Using the browser', detail: 'Compare two bowls', state: 'running', seconds: 4, count: 1, ...over });
const views = (count: number, run = RUN) => ({ views: [{ run, count }] });
const reply = (items: Step[], over: Partial<Message> = {}): Message => ({
  id: 5, role: 'assistant', origin: 'companion', status: 'running', reply_to: null, client_id: null, session: 's',
  at: '2026-01-05T09:00:00+00:00', activity: { state: 'tool' }, parts: [], steps: { seconds: 9, items }, ...over,
});

/** The pictures the page has asked for; a test decides when each one is there. */
let asked: { src: string; onload: () => void; onerror: () => void }[] = [];
const small = () => document.querySelector<HTMLElement>('.now');
const beside = () => document.querySelector<HTMLElement>('.beside');
const large = () => document.querySelector('dialog')!;
const button = (name: string | RegExp) => screen.getByRole('button', { name });

async function show(message: Message, width = 390) {
  vi.stubGlobal('innerWidth', width);
  vi.stubGlobal('matchMedia', (query: string) => ({ matches: query.includes('900px') && width >= 900, addEventListener() {}, removeEventListener() {} }));
  chat.messages = [message];
  const view = render(Companion);
  await tick();
  const dialog = large();
  dialog.showModal = () => dialog.setAttribute('open', '');
  dialog.close = () => { dialog.removeAttribute('open'); dialog.dispatchEvent(new Event('close')); };
  return view;
}
async function now(message: Message) {
  chat.messages = [message];
  await tick();
}
async function loaded(at = -1) {
  asked.at(at)!.onload();
  await tick();
}

// jsdom has dialog markup but no top layer.
HTMLDialogElement.prototype.showModal ??= function () { this.open = true; };

beforeEach(async () => {
  vi.useFakeTimers();
  store.reset();
  store.connection = 'live';
  Object.assign(chat, { messages: [], pending: [], status: 'live', hasOlder: false, available: true, openCards: null, starting: false });
  history.replaceState(null, '', '#/chat');
  vi.spyOn(transport, 'connect').mockResolvedValue(undefined);
  vi.spyOn(transport, 'stop').mockImplementation(() => {});
  vi.spyOn(chat, 'open').mockImplementation(() => {});
  vi.spyOn(chat, 'probe').mockResolvedValue(undefined);
  vi.stubGlobal('scrollTo', () => {});
  asked = [];
  vi.stubGlobal('Image', class { src = ''; onload = () => {}; onerror = () => {}; constructor() { asked.push(this); } });
});
afterEach(() => {
  cleanup();
  vi.useRealTimers();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
  history.replaceState(null, '', location.pathname);
});

describe('while the browser is used', () => {
  it('keeps the place from the start, and the old picture until the new one is there', async () => {
    await show(reply([browser()]));
    expect(small()!.textContent).toContain('The page will appear here.');
    expect(small()!.textContent).toContain('What Nous sees now');
    expect(beside()).toBeNull();
    await now(reply([browser(views(1))]));
    expect(small()!.querySelector('img')).toBeNull();
    await loaded();
    expect(screen.getByAltText("Nous's browser, picture 1").getAttribute('src')).toBe(url(1));
    // Two more while the next one loads: only the newest is asked for afterwards.
    await now(reply([browser(views(2))]));
    await now(reply([browser(views(4))]));
    expect(screen.getByAltText("Nous's browser, picture 1")).toBeTruthy();
    await loaded();
    await loaded();
    expect(asked.map((image) => image.src)).toEqual([url(1), url(2), url(4)]);
    expect(screen.getByAltText("Nous's browser, picture 4")).toBeTruthy();
  });

  it('goes on after a picture that does not load', async () => {
    await show(reply([browser(views(1))]));
    asked[0].onerror();
    await tick();
    expect(asked).toHaveLength(1);
    await now(reply([browser(views(2))]));
    await loaded();
    expect(screen.getByAltText("Nous's browser, picture 2")).toBeTruthy();
  });

  it('shows the pictures of the run before while the next run has none yet', async () => {
    await show(reply([browser({ state: 'done', ...views(2) }), browser()]));
    await loaded();
    expect(small()!.querySelector('img')!.getAttribute('src')).toBe(url(2));
    expect(document.querySelectorAll('.now')).toHaveLength(1);
  });

  it('stands beside a wide chat with the reason, takes no focus, and goes 3 seconds after the step', async () => {
    await show(reply([browser(views(1))]), 1600);
    await loaded();
    expect(small()).toBeNull();
    expect(screen.getByRole('complementary', { name: "Nous's browser" }).textContent).toContain('Compare two bowls');
    expect(document.activeElement).toBe(document.body);
    await now(reply([browser({ state: 'done', ...views(1) }), browser({ kind: 'think', label: 'Thinking', detail: null })]));
    await vi.advanceTimersByTimeAsync(2900);
    expect(beside()).not.toBeNull();
    await vi.advanceTimersByTimeAsync(200);
    expect(beside()).toBeNull();
    await now(reply([browser({ state: 'done', ...views(1) }), browser()]));
    expect(beside()).not.toBeNull();
  });

  it('can add the steps to the automatic view and leaves an older reply open', async () => {
    const earlier = reply([browser({ state: 'done' })], { id: 4, status: 'done' });
    await show(reply([browser(views(1))]), 1600);
    await fireEvent.click(beside()!.querySelector<HTMLButtonElement>('.link')!);
    expect(beside()!.textContent).toContain('What Nous is doing');
    expect(small()).toBeNull();
    chat.messages = [earlier, reply([browser(views(2))])];
    await tick();
    await fireEvent.click(screen.getAllByRole('button', { name: 'Details' })[0]);
    expect(beside()!.textContent).toContain('What Nous did');
    expect(beside()!.querySelector('.view')).toBeNull();
    expect(beside()!.textContent).not.toContain('Compare two bowls');
  });

  it('moves the live picture into the sheet and back when it is dismissed', async () => {
    await show(reply([browser(views(1))]));
    await fireEvent.click(button('Details'));
    expect(small()).toBeNull();
    const sheet = document.querySelector('dialog#reply-details')!;
    expect(sheet.querySelector('.view')).toBeTruthy();
    await fireEvent(sheet, new Event('cancel', { cancelable: true }));
    expect(small()).not.toBeNull();
  });

  it('stays hidden for this reply and comes back with the next', async () => {
    await show(reply([browser(views(1))]), 1600);
    await fireEvent.click(button('Hide'));
    expect(beside()).toBeNull();
    await now(reply([browser(views(3))]));
    expect(beside()).toBeNull();
    await now(reply([browser()], { id: 9 }));
    expect(beside()).not.toBeNull();
  });

  it('shows nothing for a reply to Telegram', async () => {
    await show(reply([browser()], { origin: 'telegram' }));
    expect(small()).toBeNull();
  });

  it('is large on a press and follows the newest picture until the reader goes back', async () => {
    await show(reply([browser(views(3))]));
    await loaded();
    const opener = button("Nous's browser, picture 3");
    await fireEvent.click(opener);
    const picture = () => large().querySelector('img')!.getAttribute('src');
    expect(large().open && picture()).toBe(url(3));
    await now(reply([browser(views(4))]));
    expect(picture()).toBe(url(4));
    await fireEvent.click(button('Previous'));
    await now(reply([browser(views(5))]));
    expect(picture()).toBe(url(3));
    expect(large().textContent).toContain('Picture 3 of 5');
    await fireEvent.click(button('Next'));
    await fireEvent.click(button('Next'));
    await now(reply([browser(views(6))]));
    expect(picture()).toBe(url(6));
    expect(button('Next').getAttribute('aria-disabled')).toBe('true');
    // The step ends and the small picture goes: the large one stays until it is closed.
    await now(reply([browser({ state: 'done', ...views(6) })], { status: 'done', activity: null }));
    await vi.advanceTimersByTimeAsync(3100);
    expect(large().open && picture()).toBe(url(6));
  });
});

describe('afterwards', () => {
  const done = (step: Partial<Step>) => reply([browser({ state: 'done', ...step })], { status: 'done', activity: null });
  const joined = { views: [{ run: RUN, count: 5 }, { run: LATER, count: 3 }], count: 2 };
  const status = (answer: (path: string) => number) => vi.spyOn(chat, 'viewStatus').mockImplementation(async ({ run, n }) => answer(url(n, run)));

  async function press(name: string) {
    await fireEvent.click(button(name));
    await vi.advanceTimersByTimeAsync(0);
  }

  it('shows the pictures of joined runs one after the other', async () => {
    status(() => 200);
    await show(done(joined));
    expect(asked).toHaveLength(0);
    await fireEvent.click(button('Details'));
    await press('Show 8 pictures');
    expect(large().querySelector('img')!.getAttribute('src')).toBe(url(1));
    expect(button('Previous').getAttribute('aria-disabled')).toBe('true');
    for (let i = 0; i < 5; i += 1) await fireEvent.click(button('Next'));
    expect(large().querySelector('img')!.getAttribute('src')).toBe(url(1, LATER));
    await fireEvent.click(within(large()).getByRole('button', { name: 'Close' }));
    expect(document.activeElement).toBe(button('Show 8 pictures'));
  });

  it('shows what is left when one of the runs is gone', async () => {
    status((path) => (path.includes(RUN) ? 410 : 200));
    await show(done(joined));
    await fireEvent.click(button('Details'));
    await press('Show 8 pictures');
    expect(large().textContent).toContain('Picture 1 of 3');
  });

  it('says so when they are gone, and offers another try when they only did not load', async () => {
    const answer = status(() => 503);
    await show(done(views(1)));
    await fireEvent.click(button('Details'));
    await press('Show 1 picture');
    expect(screen.getByText('The pictures could not be loaded.')).toBeTruthy();
    answer.mockImplementation(async () => 410);
    await press('Show 1 picture');
    expect(screen.getByText('These pictures were kept for 7 days.')).toBeTruthy();
    expect(screen.queryByRole('button', { name: 'Show 1 picture' })).toBeNull();
    expect(large().open).toBe(false);
  });

  it('offers nothing at a step without pictures', async () => {
    await show(done({}));
    await fireEvent.click(button('Details'));
    expect(screen.queryByRole('button', { name: /picture/ })).toBeNull();
  });
});

describe('with the updates', () => {
  it('keeps the live reply available when returning from the Updates reader', async () => {
    vi.spyOn(chat, 'updates').mockResolvedValue({ updates: [], more: false, unread: 0 });
    await show(reply([browser(views(2))]), 1600);
    await loaded();
    expect(beside()).not.toBeNull();
    for (const open of [true, false]) {
      location.hash = open ? '#/updates' : '#/chat';
      window.dispatchEvent(new Event('hashchange'));
      await vi.advanceTimersByTimeAsync(0);
      expect([!!small(), !!beside()]).toEqual([false, !open]);
    }
  });

  it('takes no result link for the reply', async () => {
    await show(reply([browser(views(2))]));
    const link: Message = {
      ...reply([]), id: 6, role: 'result', origin: 'background', status: 'done', activity: null, steps: null,
      parts: [{ type: 'text', text: 'Finished: Garden plan', update: 18 }],
    };
    chat.messages = [reply([browser(views(2))]), link];
    await vi.advanceTimersByTimeAsync(9000);
    expect(screen.getByRole('link', { name: 'Finished: Garden plan' })).toBeTruthy();
    expect(small()!.textContent).toContain('What Nous sees now');
  });
});

describe('while a computer is used', () => {
  const PC = 'screen-0123456789ab';
  const step = (count: number, over: Partial<Step> = {}): Step => ({
    kind: 'service', label: 'Used a connected service', detail: 'Open the notes', state: 'done', seconds: 4, count: 2,
    views: [{ run: PC, count, source: 'computer' }], ...over,
  });
  const think: Step = { kind: 'think', label: 'Thinking', detail: null, state: 'running', seconds: 1, count: 1 };

  it('says so, keeps the place before the first picture and stays while Nous thinks between the steps', async () => {
    await show(reply([step(0, { state: 'running' })]), 1600);
    expect(screen.getByRole('complementary', { name: "Nous's computer" }).textContent).toContain('The screen will appear here.');
    await now(reply([step(1), think]));
    await loaded();
    expect(screen.getByAltText("Nous's computer, picture 1").getAttribute('src')).toBe(url(1, PC));
    await vi.advanceTimersByTimeAsync(9000);
    expect(beside()!.textContent).toContain('Open the notes');
    // Another tool, or the end of the reply, closes it after 3 seconds.
    await now(reply([step(1), { ...think, kind: 'memory', label: 'Looking in memory' }]));
    await vi.advanceTimersByTimeAsync(2900);
    expect(beside()).not.toBeNull();
    await vi.advanceTimersByTimeAsync(200);
    expect(beside()).toBeNull();
  });

  it('gives the place the shape of the screen, from the first picture on', async () => {
    const place = () => small()!.querySelector<HTMLElement>('.view')!.style.aspectRatio;
    await show(reply([step(0, { state: 'running' })]));
    expect(place()).toBe('16 / 9');
    const sized = { views: [{ run: PC, count: 1, source: 'computer' as const, width: 1568, height: 656 }] };
    await now(reply([step(1, sized), think]));
    expect(place()).toBe('1568 / 656');
    await loaded();
    expect(place()).toBe('1568 / 656');
    await now(reply([step(1, sized), browser()]));
    expect(place()).toBe('');
  });

  it('shows a picture in its own size on a press, only when it had to be made smaller', async () => {
    let own = 200;
    vi.spyOn(HTMLElement.prototype, 'clientWidth', 'get').mockReturnValue(360);
    vi.spyOn(HTMLImageElement.prototype, 'naturalWidth', 'get').mockImplementation(() => own);
    HTMLElement.prototype.scrollTo = () => {};
    await show(reply([step(1), think]));
    await loaded();
    await fireEvent.click(small()!.querySelector('button')!);
    const picture = () => large().querySelector<HTMLButtonElement>('.picture')!;
    expect(picture().disabled).toBe(true);
    own = 1568;
    await fireEvent.load(picture().querySelector('img')!);
    await fireEvent.click(picture());
    expect(large().querySelector('.full')).not.toBeNull();
    await fireEvent.click(picture());
    expect(large().querySelector('.full')).toBeNull();
    await fireEvent.click(large().querySelector('.ground')!);
    expect(large().open).toBe(false);
  });

  it('stands under the step on a narrow page, and shows one source at a time', async () => {
    await show(reply([browser({ state: 'done', ...views(3) }), step(0, { state: 'running' })]));
    expect(small()!.textContent).toContain('The screen will appear here.');
    expect(screen.queryByRole('button', { name: 'Show 3 pictures' })).toBeNull();
    await fireEvent.click(button('Details'));
    expect(button('Show 3 pictures')).toBeTruthy();
    await fireEvent.click(button('Close'));
    await now(reply([browser({ state: 'done', ...views(3) }), step(2), think]));
    await loaded();
    await fireEvent.click(small()!.querySelector('button')!);
    expect(large().querySelector('img')!.alt).toBe("Nous's computer, picture 5");
    await fireEvent.click(button('Previous'));
    await fireEvent.click(button('Previous'));
    expect(large().querySelector('img')!.alt).toBe("Nous's browser, picture 3");
  });

  it('offers no pictures where there are none, and leaves other services alone', async () => {
    await show(reply([step(0), { ...step(0), views: undefined, state: 'running' }]));
    expect(small()).toBeNull();
    expect(screen.queryByRole('button', { name: /pictures?$/ })).toBeNull();
  });
});
