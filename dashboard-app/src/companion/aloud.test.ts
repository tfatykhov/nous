import { cleanup, fireEvent, render, screen } from '@testing-library/svelte';
import { tick } from 'svelte';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { aloud, pieces } from './aloud.svelte';
import Companion from './Companion.svelte';
import { store } from './store.svelte';
import { chat, type Message, type Part } from './talk.svelte';
import { transport } from './transport';

// Read aloud: the browser's speech is replaced by one that says nothing and is moved on by hand.

const LOCAL = { lang: 'en-US', localService: true, name: 'Made-up voice' };
class Utterance {
  voice: unknown;
  onend?: () => void;
  onerror?: () => void;
  constructor(public text: string) {}
}

let voices: object[];
let said: Utterance[];
let speech: EventTarget & { getVoices(): object[]; speak(u: Utterance): void; cancel: ReturnType<typeof vi.fn> };
const words = () => said.map((u) => u.text);
const settle = async () => {
  for (let i = 0; i < 5; i += 1) await Promise.resolve();
  await tick();
};

let agent = 'Mozilla/5.0 (Windows NT 10.0; Win64; x64)';
beforeEach(() => {
  voices = [LOCAL];
  said = [];
  agent = 'Mozilla/5.0 (Windows NT 10.0; Win64; x64)';
  speech = Object.assign(new EventTarget(), {
    getVoices: () => voices, speak: (u: Utterance) => void said.push(u), cancel: vi.fn(),
  });
  vi.stubGlobal('speechSynthesis', speech);
  vi.stubGlobal('SpeechSynthesisUtterance', Utterance);
  vi.spyOn(navigator, 'userAgent', 'get').mockImplementation(() => agent);
});
afterEach(() => {
  aloud.stop();
  cleanup();
  vi.useRealTimers();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
  location.hash = '';
});

describe('the voice', () => {
  it('reads one text after the other with the first English voice of the device', async () => {
    voices = [{ lang: 'de-DE', localService: true }, { lang: 'en-GB', localService: false }, LOCAL, { lang: 'en-GB', localService: true }];
    void aloud.start(4, ['One.', 'Two.']);
    await settle();
    expect(words()).toEqual(['One.']);
    expect(said[0].voice).toBe(LOCAL);
    said[0].onend!();
    expect(words()).toEqual(['One.', 'Two.']);
    expect(aloud.id).toBe(4);
    said[1].onend!();
    expect(aloud.id).toBe(0);
    expect(aloud.note.text).toBe('');
  });

  it.each([
    ['only one from the network', [{ lang: 'en-US', localService: false }]],
    ['only another language', [{ lang: 'es-ES', localService: true }]],
  ])('says that there is none: %s', async (_, list) => {
    voices = list;
    void aloud.start(4, ['One.']);
    await settle();
    expect(said).toEqual([]);
    expect(aloud.id).toBe(0);
    expect(aloud.note).toEqual({ of: 4, text: 'This device has no English voice installed.' });
  });

  it('waits for the list of voices, but not for ever', async () => {
    vi.useFakeTimers();
    voices = [];
    void aloud.start(4, ['One.']);
    await vi.advanceTimersByTimeAsync(500);
    expect(aloud.id).toBe(4);
    voices = [LOCAL];
    speech.dispatchEvent(new Event('voiceschanged'));
    await vi.advanceTimersByTimeAsync(0);
    expect(words()).toEqual(['One.']);

    voices = [];
    void aloud.start(5, ['Two.']);
    await vi.advanceTimersByTimeAsync(2000);
    expect(words()).toEqual(['One.']);
    expect(aloud.note.of).toBe(5);
  });

  it('says nothing when it was stopped while it waited', async () => {
    vi.useFakeTimers();
    voices = [];
    void aloud.start(4, ['One.']);
    aloud.stop();
    voices = [LOCAL];
    await vi.advanceTimersByTimeAsync(2000);
    expect(said).toEqual([]);
    expect(aloud.note.text).toBe('');
  });

  it('does not read in a browser on Android, also when a tablet calls itself Linux', async () => {
    agent = 'Mozilla/5.0 (Linux; Android 15) Chrome/140 Mobile';
    void aloud.start(4, ['One.']);
    expect(aloud.note.text).toBe('Read aloud works in the Nous app on this device.');
    agent = 'Mozilla/5.0 (X11; Linux x86_64) Chrome/140';
    vi.stubGlobal('matchMedia', () => ({ matches: true }));
    void aloud.start(5, ['One.']);
    expect(aloud.note.of).toBe(5);
    vi.stubGlobal('matchMedia', () => ({ matches: false })); // a computer with Linux
    void aloud.start(6, ['One.']);
    await settle();
    expect(words()).toEqual(['One.']);
  });

  it('ignores the end and the error of an older reading, and tells an error of its own', async () => {
    void aloud.start(4, ['One.', 'Two.']);
    await settle();
    void aloud.start(5, ['Three.']);
    await settle();
    expect(speech.cancel).toHaveBeenCalledOnce();
    said[0].onend!();
    said[0].onerror!();
    expect(words()).toEqual(['One.', 'Three.']);
    expect(aloud.id).toBe(5);
    said[1].onerror!();
    expect(aloud.id).toBe(0);
    expect(aloud.note).toEqual({ of: 5, text: 'Reading aloud did not work. Try again.' });
  });

  it('does not leave Stop standing when the voice dies without a word, and gives each piece its own time', async () => {
    vi.useFakeTimers();
    void aloud.start(4, ['One.', 'Two.']);
    await vi.advanceTimersByTimeAsync(50_000);
    said[0].onend!();
    await vi.advanceTimersByTimeAsync(50_000);
    expect(aloud.id).toBe(4);
    await vi.advanceTimersByTimeAsync(10_000);
    expect(aloud.id).toBe(0);
    expect(speech.cancel).toHaveBeenCalledOnce();
    expect(aloud.note).toEqual({ of: 4, text: 'Reading aloud did not work. Try again.' });
  });

  it('cuts long texts at the ends of sentences, and a long sentence between words', () => {
    expect(pieces('It was 21.5 degrees. Fine.')).toEqual(['It was 21.5 degrees. Fine.']);
    const sentence = `The ${'word '.repeat(23)}end.`;
    expect(pieces(`${sentence} ${sentence} ${sentence}`)).toEqual([sentence, sentence, sentence]);
    const endless = 'word '.repeat(100).trim();
    const cut = pieces(endless);
    expect(cut.join(' ')).toBe(endless);
    expect(Math.max(...cut.map((s) => s.length))).toBeLessThanOrEqual(160);
    expect(pieces('x'.repeat(450)).join('')).toBe('x'.repeat(450));
  });
});

describe('Read aloud under a reply', () => {
  let id = 100;
  const reply = (over: Partial<Message> = {}): Message => ({
    id: ++id, role: 'assistant', origin: 'companion', status: 'done', reply_to: null, client_id: null, session: 's',
    at: '2026-01-05T09:00:00+00:00', activity: null, parts: [{ type: 'text', text: `Text ${id}.` }], ...over,
  });
  async function show(...messages: Message[]) {
    chat.messages = messages;
    const view = render(Companion);
    await tick();
    return view;
  }
  const buttons = () => screen.queryAllByRole('button', { name: 'Read aloud' });
  async function read(at = 0) {
    await fireEvent.click(buttons()[at]);
    await settle();
  }

  beforeEach(async () => {
    sessionStorage.clear();
    localStorage.clear();
    store.reset();
    store.connection = 'live';
    Object.assign(chat, { messages: [], previous: [], pending: [], unread: 0, updateGroup: undefined, about: null, status: 'live', hasOlder: false, available: true, openCards: null, starting: false });
    location.hash = '#/chat';
    await new Promise((r) => setTimeout(r, 0));
    vi.spyOn(transport, 'connect').mockResolvedValue(undefined);
    vi.spyOn(transport, 'stop').mockImplementation(() => {});
    vi.spyOn(chat, 'open').mockImplementation(() => {});
    vi.spyOn(chat, 'probe').mockResolvedValue(undefined);
    vi.stubGlobal('scrollTo', () => {});
  });

  it('shows live reading only for a ready reply, waits for a tap and falls back on finish', async () => {
    const fetch = vi.fn(async (_url: string, options: RequestInit) => {
      if (options.method === 'GET') return Response.json({ provider: 'deepgram', usable: true });
      throw new Error('Offline');
    });
    vi.stubGlobal('fetch', fetch);
    vi.stubGlobal('Audio', vi.fn(function () {
      return { play: async () => {}, pause() {}, removeAttribute() {}, load() {} };
    }));
    const live = reply({ status: 'running', activity: { state: 'writing' } });
    await show(live);
    await vi.waitFor(() => expect(aloud.live).toBe(true));
    expect(buttons()).toHaveLength(0);
    chat.messages = [{ ...live, voice_ready: true }];
    await tick();
    expect(buttons()).toHaveLength(1);
    expect(fetch).toHaveBeenCalledOnce();
    expect(words()).toEqual([]);
    await read();
    await vi.waitFor(() => expect(aloud.waiting).toBe(live.id));
    expect(screen.getByRole('button', { name: 'Stop reading' })).toBeTruthy();
    expect(words()).toEqual([]);
    chat.messages = [{ ...live, status: 'stopped', parts: [{ type: 'text', text: 'All the words.' }] }];
    await settle();
    expect(words()).toEqual(['All the words.']);
    expect(aloud.note.text).toContain('device voice');
  });

  it('only offers the device setting with Deepgram and keeps Attach beside it', async () => {
    vi.stubGlobal('fetch', vi.fn(async () => Response.json({ provider: 'deepgram', usable: true })));
    vi.stubGlobal('Audio', vi.fn(function () { return { play: async () => {} }; }));
    await show(reply({ status: 'running', activity: { state: 'thinking' } }));
    const control = await screen.findByRole('switch', { name: 'Read replies aloud' }) as HTMLInputElement;
    expect(control.checked).toBe(false);
    expect(control.parentElement?.parentElement?.contains(screen.getByRole('button', { name: 'Attach' }))).toBe(true);
    await fireEvent.click(control);
    expect(control.checked).toBe(true);
    expect(aloud.id).toBe(0);
    await fireEvent.click(control);
    vi.stubGlobal('fetch', vi.fn(async () => Response.json({ provider: 'device' })));
    aloud.open();
    await vi.waitFor(() => expect(screen.queryByRole('switch', { name: 'Read replies aloud' })).toBeNull());
  });

  it('stands beside Copy on a finished reply that has something to say', async () => {
    const code: Part[] = [{ type: 'text', text: '```sh\nls\n```' }];
    await show(reply(), reply({ status: 'stopped' }), reply({ parts: code }), reply({ role: 'user' }), reply({ status: 'running', activity: { state: 'writing' } }));
    expect(screen.getAllByRole('button', { name: 'Copy reply' })).toHaveLength(3);
    expect(buttons()).toHaveLength(2);
    expect(buttons()[0].previousElementSibling).toBe(screen.getAllByRole('button', { name: 'Copy reply' })[0]);
  });

  it('turns into Stop while it reads; another reply takes over', async () => {
    await show(reply(), reply());
    expect(said).toEqual([]);
    await read();
    const stop = screen.getByRole('button', { name: 'Stop reading' });
    expect(stop.textContent).toBe('Stop');
    await read(); // the one that is left is the other reply's
    expect(words()).toEqual([`Text ${id - 1}.`, `Text ${id}.`]);
    expect(screen.getAllByRole('button', { name: 'Stop reading' })).toHaveLength(1);
    await fireEvent.click(screen.getByRole('button', { name: 'Stop reading' }));
    expect(buttons()).toHaveLength(2);
    expect(speech.cancel).toHaveBeenCalledTimes(2);
  });

  it('says below the line why it does not read, once also to a screen reader', async () => {
    voices = [{ lang: 'en-US', localService: false }];
    const { container } = await show(reply());
    await read();
    const why = 'This device has no English voice installed.';
    expect(container.querySelector('.reply .note')?.textContent).toBe(why);
    expect(container.querySelector('.chat > [role=status]')?.textContent).toBe(why);
  });

  it('keeps that sentence until the next press or until the reply has left the screen', async () => {
    voices = [{ lang: 'en-US', localService: false }];
    const first = reply();
    const { container } = await show(first, reply());
    const notes = () => [...container.querySelectorAll('.reply')].map((row) => !!row.querySelector('.note'));
    await read(0);
    vi.spyOn(document, 'visibilityState', 'get').mockReturnValue('hidden');
    await fireEvent(document, new Event('visibilitychange'));
    const audio = container.querySelector('.reply')!.appendChild(document.createElement('audio'));
    await fireEvent(audio, new Event('play'));
    expect(notes()).toEqual([true, false]);
    await read(1);
    expect(notes()).toEqual([false, true]);
    // The button is drawn in another place now: the sentence stays, and is not said again.
    const said = container.querySelector('.chat > [role=status]')!;
    const changes = vi.fn();
    new MutationObserver(changes).observe(said, { childList: true, characterData: true, subtree: true });
    chat.messages = [...chat.messages, reply({ role: 'user' })];
    await settle();
    expect(notes()).toEqual([false, true]);
    expect(changes).not.toHaveBeenCalled();
    location.hash = '#/chat/earlier';
    await new Promise((r) => setTimeout(r, 0));
    location.hash = '#/chat';
    await new Promise((r) => setTimeout(r, 0));
    await tick();
    expect(notes()).toEqual([false, false]);
    await read(0);
    expect(notes()).toEqual([true, false]);
    chat.messages = [];
    await tick();
    expect(aloud.note.text).toBe('');
    expect(container.querySelector('.chat > [role=status]')?.textContent).toBe('');
  });

  it('goes on when the owner writes, although the button is drawn in another place', async () => {
    const first = reply();
    await show(first);
    await read();
    chat.messages = [first, reply({ role: 'user' })];
    await tick();
    expect(aloud.id).toBe(first.id);
    expect(screen.getByRole('button', { name: 'Stop reading' })).toBeTruthy();
  });

  it.each<[string, () => unknown]>([
    ['New chat', () => {
      vi.spyOn(chat, 'startNew').mockReturnValue(new Promise(() => {}));
      return fireEvent.click(screen.getByRole('button', { name: 'New chat' }));
    }],
    ['a new chat from elsewhere', () => (chat.messages = [])],
    ['leaving the chat', async () => {
      location.hash = '#/';
      await new Promise((r) => setTimeout(r, 0));
    }],
    ['earlier conversations', async () => {
      location.hash = '#/chat/earlier';
      await new Promise((r) => setTimeout(r, 0));
    }],
    ['the end of the login', () => (chat.status = 'signin')],
    ['the chat switched off', () => (chat.status = 'off')],
    ['a refused page', () => (store.connection = 'refused')],
    ['hiding the page', () => {
      vi.spyOn(document, 'visibilityState', 'get').mockReturnValue('hidden');
      return fireEvent(document, new Event('visibilitychange'));
    }],
  ])('stops at %s', async (_, happens) => {
    await show(reply());
    await read();
    expect(aloud.id).toBe(id);
    await happens();
    await tick();
    expect(aloud.id).toBe(0);
    expect(speech.cancel).toHaveBeenCalled();
  });

  it('and other sounds do not play at the same time', async () => {
    const { container } = await show(
      reply({ parts: [{ type: 'web_media', kind: 'video', title: 'Tides', url: 'https://youtu.be/Abcd1234_ef', site: 'youtu.be' }] }), reply());
    const audio = container.querySelector('.reply')!.appendChild(document.createElement('audio'));
    const pause = vi.spyOn(audio, 'pause').mockImplementation(() => {});
    await read();
    expect(pause).toHaveBeenCalledOnce();
    await fireEvent(audio, new Event('play'));
    expect(aloud.id).toBe(0);
    await read();
    expect(aloud.id).toBe(id);
    await fireEvent.click(screen.getByRole('button', { name: /^Play video/ }));
    expect(aloud.id).toBe(0);
  });
});

describe('Deepgram playback', () => {
  const audio = { src: '', play: vi.fn(async () => {}), pause: vi.fn(), removeAttribute: vi.fn(), load: vi.fn(),
    onended: null as null | (() => void), onerror: null as null | (() => void) };
  let get: ReturnType<typeof vi.fn>;
  let requests: number[];
  const mp3 = () => new Response('mp3', {
    headers: { 'content-type': 'audio/mpeg', 'content-length': '3', 'X-Voice-Pieces': '3' },
  });

  beforeEach(async () => {
    requests = [];
    vi.stubGlobal('Audio', vi.fn(function () { return audio; }));
    vi.stubGlobal('URL', class extends URL {
      static createObjectURL() { return 'blob:sample'; }
      static revokeObjectURL() {}
    });
    get = vi.fn(async (path: string, options: RequestInit) => {
      if (path.endsWith('/pieces')) return Response.json({ pieces: ['One.', 'Two.', 'Three.'] });
      if (options.method === 'GET') return Response.json({ provider: 'deepgram', usable: true });
      requests.push(JSON.parse(String(options.body)).piece);
      return mp3();
    });
    vi.stubGlobal('fetch', get);
    aloud.open();
    await vi.waitFor(() => expect(get).toHaveBeenCalledOnce());
    await settle();
  });
  afterEach(() => aloud.close());

  it('repeats only an unpaid wait, then ends quietly at the next index', async () => {
    const live = mp3();
    live.headers.set('X-Voice-Pieces', '-1');
    // The three pieces ahead wait together. When the reply ends after one, the first is told so and the others are refused.
    const past = () => Response.json({ error: { code: 'BAD_VOICE_REQUEST', message: 'No.' } }, { status: 400 });
    get.mockResolvedValueOnce(live)
      .mockResolvedValueOnce(new Response(null, { status: 202 })).mockResolvedValueOnce(past()).mockResolvedValueOnce(past())
      .mockResolvedValueOnce(new Response(null, { status: 204 }));
    const playing = aloud.start(10, []);
    await vi.waitFor(() => expect(get).toHaveBeenCalledTimes(6));
    expect(get.mock.calls.slice(1).map(([, options]) => JSON.parse(options.body).piece)).toEqual([0, 1, 2, 3, 1]);
    expect(aloud.id).toBe(10);
    audio.onended!();
    await playing;
    expect(aloud.id).toBe(0);
    expect(aloud.note.text).toBe('');
    expect(words()).toEqual([]);
  });

  it('keeps going from a live piece to the final count', async () => {
    const live = mp3();
    live.headers.set('X-Voice-Pieces', '-1');
    const last = mp3();
    last.headers.set('X-Voice-Pieces', '2');
    get.mockResolvedValueOnce(live).mockResolvedValueOnce(last)
      .mockResolvedValue(new Response(null, { status: 204 }));
    const playing = aloud.start(10, []);
    await vi.waitFor(() => expect(get).toHaveBeenCalledTimes(5));
    audio.onended!();
    await settle();
    audio.onended!();
    await playing;
    expect(aloud.id).toBe(0);
    expect(get).toHaveBeenCalledTimes(5);
    expect(words()).toEqual([]);
  });

  it('prepares three pieces while one plays and keeps their order when a later one is ready first', async () => {
    const sent: Record<number, (r: Response) => void> = {};
    const heard: string[] = [];
    vi.stubGlobal('URL', class extends URL {
      static createObjectURL(bytes: Blob) { return 'blob:' + bytes.size; }
      static revokeObjectURL() {}
    });
    audio.play.mockImplementation(async () => { if (audio.src.startsWith('blob:')) heard.push(audio.src); });
    get.mockImplementation((_path: string, options: RequestInit) =>
      new Promise<Response>((resolve) => { sent[JSON.parse(String(options.body)).piece] = resolve; }));
    const piece = (n: number) => new Response('x'.repeat(n + 1), {
      headers: { 'content-type': 'audio/mpeg', 'X-Voice-Pieces': '5' },
    });
    const playing = aloud.start(10, []);
    sent[0](piece(0));
    await vi.waitFor(() => expect(Object.keys(sent)).toEqual(['0', '1', '2', '3']));
    sent[3](piece(3));
    sent[2](piece(2));
    audio.onended!();
    await settle();
    expect(heard).toEqual(['blob:1']);
    sent[1](piece(1));
    await vi.waitFor(() => expect(Object.keys(sent)).toHaveLength(5));
    sent[4](piece(4));
    for (let n = 2; n <= 5; n += 1) {
      await vi.waitFor(() => expect(heard).toHaveLength(n));
      audio.onended!();
    }
    await playing;
    audio.play.mockImplementation(async () => {});
    expect(heard).toEqual(['blob:1', 'blob:2', 'blob:3', 'blob:4', 'blob:5']);
  });

  it('unlocks once during the press and asks for each piece once', async () => {
    agent = 'Android';
    const playing = aloud.start(10, ['Hello']);
    expect(audio.play).toHaveBeenCalled();
    expect(requests).toEqual([0]);
    await vi.waitFor(() => expect(requests).toEqual([0, 1, 2]));
    expect(aloud.id).toBe(10);
    audio.onended!();
    await settle();
    audio.onended!();
    await settle();
    audio.onended!();
    await playing;
    expect(requests).toEqual([0, 1, 2]);
    expect(aloud.id).toBe(0);
    expect(Audio).toHaveBeenCalledOnce();
    expect(words()).toEqual([]);
  });

  it('finishes the playing piece then uses the local voice from a failed lookahead', async () => {
    const long = 'Long sentence. '.repeat(22).trim();
    get.mockResolvedValueOnce(mp3()).mockRejectedValueOnce(new Error()).mockResolvedValueOnce(mp3())
      .mockResolvedValueOnce(Response.json({ pieces: ['Already read.', long, 'Last.'] }));
    const playing = aloud.start(4, ['All the words.']);
    await vi.waitFor(() => expect(get).toHaveBeenCalledTimes(4));
    expect(words()).toEqual([]);
    audio.onended!();
    await playing;
    expect(words()[0].length).toBeLessThanOrEqual(160);
    expect(aloud.note.text).toContain('device voice');
    for (let i = 0; i < said.length; ++i) said[i].onend!();
    expect(words().join(' ')).toBe(long + ' Last.');
  });

  it('ends without reading again when only the look ahead past the last piece failed', async () => {
    get.mockResolvedValueOnce(mp3()).mockRejectedValueOnce(new Error()).mockResolvedValueOnce(mp3())
      .mockResolvedValueOnce(Response.json({ pieces: ['Already read.'] }));
    const playing = aloud.start(4, ['Already read.']);
    await vi.waitFor(() => expect(get).toHaveBeenCalledTimes(4));
    audio.onended!();
    await playing;
    expect([words(), aloud.id, aloud.note.text]).toEqual([[], 0, '']);
  });

  it('uses the server reason for a refused piece', async () => {
    const message = 'The Deepgram account has no credit left.';
    get.mockResolvedValueOnce(Response.json({ error: { code: 'VOICE_NO_CREDIT', message } }, { status: 402 }));
    await aloud.start(4, ['Hello']);
    expect(aloud.note.text).toBe(message + ' Using the device voice.');
    expect(words()).toEqual(['Hello']);
  });

  it('plays a missing or compressed transfer length', async () => {
    const first = mp3();
    first.headers.delete('content-length');
    const second = mp3();
    second.headers.set('content-length', '50');
    second.headers.set('X-Voice-Pieces', '2');
    get.mockResolvedValueOnce(first).mockResolvedValueOnce(second);
    const playing = aloud.start(10, ['Hello']);
    await vi.waitFor(() => expect(get).toHaveBeenCalledTimes(4));
    audio.onended!();
    await settle();
    audio.onended!();
    await playing;
    expect(words()).toEqual([]);
  });

  it('treats a device choice as normal and an empty answer as a failure', async () => {
    get.mockResolvedValueOnce(Response.json({ error: { code: 'DEVICE_VOICE', message: 'Local' } }, { status: 409 }));
    await aloud.start(4, ['Hello']);
    expect(words()).toEqual(['Hello']);
    expect(aloud.note.text).toBe('');
    get.mockResolvedValueOnce(new Response('', {
      headers: { 'content-type': 'audio/mpeg', 'content-length': '5', 'X-Voice-Pieces': '1' },
    }));
    await aloud.start(5, ['Hi']);
    expect(words()).toEqual(['Hello', 'Hi']);
    expect(aloud.note.text).toContain('device voice');
  });

  it('aborts pending audio on leaving without falling back', async () => {
    let signal: AbortSignal | undefined;
    get.mockImplementationOnce((_path, options) => new Promise((_ok, fail) => {
      signal = options.signal;
      signal!.addEventListener('abort', () => fail(new Error()));
    }));
    const playing = aloud.start(6, ['Hello']);
    aloud.close();
    expect(signal?.aborted).toBe(true);
    await playing;
    expect(words()).toEqual([]);
    expect(aloud.id).toBe(0);
  });
});
