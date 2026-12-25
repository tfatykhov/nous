import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { aloud } from './aloud.svelte';
import { Chat, type Message } from './talk.svelte';

let chat: Chat;
let ids: number[];
let posts: ReturnType<typeof vi.fn>;
let media: boolean;
let release: ReturnType<typeof vi.fn>;
let playback: () => Response;
let audio: { src: string; play: ReturnType<typeof vi.fn>; pause: ReturnType<typeof vi.fn>; onended?: () => void };

const tick = async () => { for (let i = 0; i < 20; i++) await Promise.resolve(); };
const reply = (id: number, status = 'done', ready = false): Message => ({
  id, role: 'assistant', status, voice_ready: ready, reply_to: id - 1, origin: 'companion', client_id: null,
  session: 's', at: '2026-12-25T10:00:00Z', activity: null, parts: [{ type: 'text', text: 'Hello.' }],
});
const enter = () => chat.enterReader(() => media);
const page = (...messages: Message[]) => {
  chat.messages = messages;
  chat.reader.update(messages);
};

beforeEach(async () => {
  localStorage.clear();
  ids = [];
  media = false;
  release = vi.fn();
  vi.stubGlobal('navigator', { wakeLock: { request: vi.fn(async () => ({ release })) } });
  vi.stubGlobal('URL', class extends URL {
    static createObjectURL() { return 'blob:voice'; }
    static revokeObjectURL() {}
  });
  audio = { src: '', play: vi.fn(async () => {}), pause: vi.fn() };
  vi.stubGlobal('Audio', vi.fn(function () { return Object.assign(audio, { load() {}, removeAttribute() {} }); }));
  vi.stubGlobal('speechSynthesis', { speak: vi.fn() });
  playback = () => new Response('mp3', { headers: { 'Content-Type': 'audio/mpeg', 'X-Voice-Pieces': '1' } });
  vi.stubGlobal('fetch', vi.fn(async (_url, options) => {
    if (options.method === 'GET') return Response.json({ provider: 'deepgram', usable: true });
    ids.push(JSON.parse(options.body).reply_id);
    return playback();
  }));
  posts = vi.fn(async () => Response.json({ id: 2 }));
  chat = new Chat({ fetchImpl: posts as typeof fetch });
  enter();
  aloud.open();
  await tick();
  expect(aloud.live).toBe(true);
});

afterEach(() => {
  chat.reader.cancel();
  chat.reader.leave();
  chat.close();
  aloud.close();
  vi.useRealTimers();
  vi.unstubAllGlobals();
  localStorage.clear();
});

it('defaults off, saves only the preference and never uses reloaded unsent messages', async () => {
  chat.send('One');
  await tick();
  page(reply(2));
  expect(ids).toEqual([]);
  chat.reader.toggle(true);
  posts.mockImplementationOnce(() => new Promise(() => {}));
  chat.send('Two');
  const client = chat.pending.at(-1)!.clientId;
  chat.reader.leave();
  chat = new Chat();
  enter();
  expect(chat.reader.enabled).toBe(true);
  expect(chat.pending.some(p => p.clientId === client)).toBe(true);
  page({ ...reply(3), role: 'user', client_id: client }, reply(4));
  expect(ids).toEqual([]);
});

it('matches the local client id before the POST returns and consumes it once', async () => {
  chat.reader.toggle(true);
  posts.mockImplementationOnce(() => new Promise(() => {}));
  chat.send('Local');
  const client = chat.pending[0].clientId;
  page({ ...reply(1), role: 'user', client_id: 'other' }, reply(2),
    { ...reply(3), origin: 'telegram' }, { ...reply(4), origin: 'phone' });
  expect(ids).toEqual([]);
  page({ ...reply(5), role: 'user', client_id: client }, reply(6, 'running', true));
  expect(ids).toEqual([6]);
  aloud.stop();
  page(reply(6));
  expect(chat.reader.enabled).toBe(true);
  expect(ids).toEqual([6]);
});

it('only the last send wins, another send stops audio and Stop ends its own reading', async () => {
  chat.reader.toggle(true);
  posts.mockResolvedValueOnce(Response.json({ id: 2 })).mockResolvedValueOnce(Response.json({ id: 4 }));
  chat.send('First');
  chat.send('Second');
  await vi.waitFor(() => expect(posts).toHaveBeenCalledTimes(2));
  await tick();
  page(reply(2));
  expect(ids).toEqual([]);
  page(reply(2), reply(4, 'running', true));
  expect(aloud.id).toBe(4);
  chat.send('Third');
  expect(aloud.id).toBe(0);
  await tick();
  page(reply(2, 'running', true));
  await chat.stop(2);
  page(reply(2));
  expect(ids).toEqual([4, 2]);
  expect(aloud.id).toBe(0);
  expect(Audio).toHaveBeenCalledOnce();
});

it('a retry arms the original client id only on the retry press', async () => {
  posts.mockResolvedValueOnce(Response.json({}, { status: 503 }));
  chat.send('Retry');
  await tick();
  const client = chat.pending[0].clientId;
  chat.reader.toggle(true);
  chat.retry(client);
  await tick();
  page(reply(2));
  expect(ids).toEqual([2]);
  expect(JSON.parse(posts.mock.calls[1][1].body).client_id).toBe(client);
});

it.each(['step', 'card'])('only the returned id can arm a %s, never a rejected or lost press', async kind => {
  chat.reader.toggle(true);
  const send = () => kind === 'step' ? chat.takeStep(1, 'Go') :
    chat.answerCard({ message: 1, id: 'x', button: 'y', values: {} });
  for (const failure of [Response.json({}, { status: 409 }), new Error('lost')]) {
    if (failure instanceof Error) posts.mockRejectedValueOnce(failure);
    else posts.mockResolvedValueOnce(failure);
    await expect(send()).rejects.toThrow();
    page({ ...reply(1), role: 'user', client_id: kind + ':1' }, reply(2));
  }
  expect(ids).toEqual([]);
  posts.mockResolvedValueOnce(Response.json({ id: 4 }));
  await send();
  page(reply(2), reply(4));
  expect(ids).toEqual([4]);
});

it.each(['failed', 'stopped', 'interrupted', 'empty', 'media', 'new', 'off', 'unloaded'])('skips %s', async reason => {
  chat.reader.toggle(true);
  chat.send('Question');
  await tick();
  media = reason === 'media';
  if (reason === 'new') await chat.startNew();
  if (reason === 'off') chat.reader.toggle(false);
  if (reason === 'unloaded') { aloud.close(true); aloud.open(); }
  page(reason === 'empty' ? { ...reply(2), parts: [] } : reply(2, ['failed', 'stopped', 'interrupted'].includes(reason) ? reason : 'done'));
  await tick();
  media = false;
  page(reply(2));
  expect(ids).toEqual([]);
});

it('keeps the last voice choice while a new one loads', async () => {
  aloud.open();
  expect(aloud.cloud).toBe(true);
});

it.each([true, false])('first fresh state on return decides whether to stay armed, ready = %s', async ready => {
  chat.reader.toggle(true);
  chat.send('Question');
  await tick();
  chat.reader.leave();
  await tick();
  expect(release).toHaveBeenCalledOnce();
  enter();
  expect(navigator.wakeLock.request).toHaveBeenCalledTimes(2);
  page(reply(2, 'running', ready));
  expect(ids).toEqual([]);
  page(reply(2));
  expect(ids).toEqual(ready ? [] : [2]);
});

it('releases after five minutes of waiting but holds throughout playback', async () => {
  vi.useFakeTimers();
  chat.reader.toggle(true);
  chat.send('Long wait');
  await tick();
  await vi.advanceTimersByTimeAsync(300001);
  expect(release).toHaveBeenCalledOnce();
  page(reply(2));
  await vi.advanceTimersByTimeAsync(300001);
  expect(release).toHaveBeenCalledOnce();
  chat.reader.toggle(false);
  await tick();
  expect(release).toHaveBeenCalledTimes(2);
  expect(aloud.id).toBe(0);
});

it('switching off leaves a manual reading alone', async () => {
  chat.reader.toggle(true);
  void aloud.start(7, ['Hello.']);
  chat.reader.toggle(false);
  chat.send('Quiet');
  expect(aloud.id).toBe(7);
});

it('never tries the device voice after a refused play or a daily limit', async () => {
  chat.reader.toggle(true);
  audio.play.mockResolvedValueOnce(undefined).mockRejectedValueOnce(new DOMException('Sound', 'NotAllowedError'));
  chat.send('Question');
  await tick();
  page(reply(2));
  await tick();
  expect(aloud.autoNote).toContain('blocked');
  expect(aloud.id).toBe(0);
  aloud.close();
  aloud.open();
  await tick();
  playback = () => Response.json({ error: { code: 'VOICE_LIMIT', message: 'Limit reached.' } }, { status: 429 });
  chat.send('More');
  await tick();
  page(reply(2));
  await tick();
  expect(aloud.autoNote).toBe('Limit reached.');
  expect(speechSynthesis.speak).not.toHaveBeenCalled();
});

it('ignores a late quick answer after a newer question, even after the older call succeeds', async () => {
  chat.reader.toggle(true);
  let answer!: (r: Response) => void;
  posts.mockImplementationOnce(() => new Promise<Response>(resolve => { answer = resolve; }));
  const late = chat.takeStep(1, 'Go');
  chat.send('Newer');
  answer(Response.json({ id: 8 }));
  await late;
  await tick();
  page(reply(8));
  expect(ids).toEqual([]);
  page(reply(8), reply(2));
  expect(ids).toEqual([2]);
});

it('does not repeat the notice or interrupt a manual reading when the lock is refused', async () => {
  vi.mocked(navigator.wakeLock.request).mockRejectedValue(new Error('disabled'));
  chat.reader.toggle(true);
  playback = () => Response.json({ error: { code: 'VOICE_LIMIT', message: 'Limit reached.' } }, { status: 429 });
  chat.send('First');
  await tick();
  page(reply(2));
  await tick();
  expect(aloud.autoNote).toBe('Limit reached.');
  posts.mockResolvedValueOnce(Response.json({ id: 4 }));
  chat.send('More');
  await tick();
  playback = () => Response.json({ error: { code: 'VOICE_NO_CREDIT', message: 'No credit.' } }, { status: 402 });
  page(reply(4));
  await tick();
  expect(aloud.autoNote).toBe('Limit reached.');
  expect(speechSynthesis.speak).not.toHaveBeenCalled();
});

it('exercises random send, stop, leave, return, ready and done orders against the chat client', async () => {
  let seed = 47821;
  function pick(n: number) {
    seed = (Math.imul(seed, 1664525) + 1013904223) >>> 0;
    return Math.floor(seed / 4294967296 * n);
  }
  const expected: number[] = [];
  let last = 0, armed = 0, reading = 0, visible = true, returning = false;
  let state = 'working';
  let active = false;
  audio.play.mockImplementation(async () => {
    if (audio.src.startsWith('blob:')) {
      expect(active).toBe(false);
      active = true;
    }
  });
  audio.pause.mockImplementation(() => { active = false; });
  chat.reader.toggle(true);
  for (let i = 0; i < 600; i++) {
    const op = pick(7);
    if (op === 0 && visible) {
      last += 2;
      armed = last;
      reading = 0;
      state = 'working';
      posts.mockResolvedValueOnce(Response.json({ id: last }));
      chat.send('Test');
    } else if (op === 1 && visible) {
      chat.reader.leave();
      reading = 0;
      visible = false;
    } else if (op === 2 && !visible) {
      enter();
      visible = true;
      returning = true;
    } else if (op === 3 && visible && last) {
      await chat.stop(last);
      armed = reading = 0;
    } else if (op === 4 && visible) {
      aloud.stop();
      reading = 0;
    } else if (op >= 5) {
      if (op === 6) state = 'done';
      else if (state === 'working') state = 'ready';
    }
    await tick();
    if (visible && last) {
      const current = reply(last, state === 'done' ? 'done' : 'running', state === 'ready');
      page(reply(last + 10000), current);
      if (armed && state !== 'working') {
        if (!returning) {
          reading = armed;
          expected.push(armed);
        }
        armed = 0;
      }
      returning = false;
    }
    await tick();
    expect(aloud.id, 'event ' + i).toBe(reading);
    expect(ids).toEqual(expected);
  }
  expect(ids.length).toBeGreaterThan(10);
  expect(Audio).toHaveBeenCalledOnce();
});
