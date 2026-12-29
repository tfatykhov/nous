import examples from '../../../tests/fixtures/a2ui_page_messages.json';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { askNous, questionText } from './pageAsk';

const fetchPage = vi.fn();
const rejected = vi.fn();
const failed = { ok: false, code: 'failed' };
const send = (controller = new AbortController()) =>
  askNous('sample', 1, examples.ask.text, controller.signal, rejected);
function reply(body: unknown, status = 200) {
  return new Response(JSON.stringify(body), { status });
}

beforeEach(() => {
  vi.useFakeTimers();
  vi.stubGlobal('fetch', fetchPage.mockReset());
  rejected.mockReset();
});
afterEach(() => {
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
  vi.useRealTimers();
});

it('uses UTF-16 lengths, trims only space and LF and rejects hidden characters', () => {
  for (const text of examples.askGoodTexts) expect(questionText(text)).toBe(text);
  for (const text of [...examples.askRefusedTexts, null, {}, '\ud800']) expect(questionText(text)).toBeNull();
  expect(questionText(examples.askTrim.input)).toBe(examples.askTrim.text);
});

it.each([[429, 'busy'], [400, 'refused'], [422, 'refused'], [403, 'unavailable'], [404, 'unavailable'], [409, 'failed']])(
  'ends a rejected send on %i', async (status, code) => {
    fetchPage.mockResolvedValue(reply({}, Number(status)));
    expect(await send()).toEqual({ ok: false, code });
    expect(rejected).toHaveBeenCalledOnce();
    expect(fetchPage).toHaveBeenCalledOnce();
  },
);

it.each([200, 302])('does not retry an HTML login response with status %i', async status => {
  const login = () => new Response('<html>Sign in</html>', { status });
  fetchPage.mockResolvedValueOnce(login());
  expect(await send()).toEqual(failed);
  fetchPage.mockResolvedValueOnce(reply(examples.askAccepted, 202)).mockResolvedValueOnce(login());
  expect(await send()).toEqual(failed);
  expect(rejected).not.toHaveBeenCalled();
  expect(fetchPage).toHaveBeenCalledTimes(3);
});

it('keeps one send id through lost acceptance, including after Hide, and skips the read', async () => {
  const controller = new AbortController();
  fetchPage.mockRejectedValueOnce(new TypeError()).mockResolvedValueOnce(reply({}, 503))
    .mockResolvedValueOnce(reply(examples.askAccepted, 202));
  const result = send(controller);
  controller.abort();
  await vi.advanceTimersByTimeAsync(4000);
  expect(await result).toEqual(failed);
  expect(fetchPage).toHaveBeenCalledTimes(3);
  const body = fetchPage.mock.calls[0][1].body;
  expect(JSON.parse(body)).toEqual({ ...examples.askSend, client_id: expect.any(String) });
  for (const [url, request] of fetchPage.mock.calls) {
    expect(url).toBe('/conversation/messages');
    expect(request.body).toBe(body);
  }
});

it('ends an unconfirmed send after one minute without claiming the server refused it', async () => {
  fetchPage.mockRejectedValue(new TypeError());
  const result = send();
  await vi.advanceTimersByTimeAsync(60000);
  expect(await result).toEqual(failed);
  expect(fetchPage).toHaveBeenCalledTimes(30);
  expect(rejected).not.toHaveBeenCalled();
});

it('paces reads after running and lost responses, pauses while hidden and returns only the answer', async () => {
  const hidden = vi.spyOn(document, 'hidden', 'get').mockReturnValue(false);
  fetchPage.mockResolvedValueOnce(reply(examples.askAccepted, 202)).mockResolvedValueOnce(reply(examples.askRunning))
    .mockRejectedValueOnce(new TypeError()).mockResolvedValueOnce(reply({}, 502)).mockResolvedValueOnce(reply(examples.askDone));
  const result = send();
  await vi.advanceTimersByTimeAsync(299);
  expect(fetchPage).toHaveBeenCalledTimes(2);
  await vi.advanceTimersByTimeAsync(2000);
  expect(fetchPage).toHaveBeenCalledTimes(3);
  await vi.advanceTimersByTimeAsync(1);
  expect(fetchPage).toHaveBeenCalledTimes(4);
  hidden.mockReturnValue(true);
  await vi.advanceTimersByTimeAsync(30000);
  expect(fetchPage).toHaveBeenCalledTimes(4);
  hidden.mockReturnValue(false);
  document.dispatchEvent(new Event('visibilitychange'));
  expect(await result).toEqual({ ok: true, data: examples.askAnswer.data });
  for (const [url] of fetchPage.mock.calls.slice(1)) expect(url).toBe('/conversation/messages/42/page-answer');
});

it('counts hidden time toward the ten minute wait', async () => {
  vi.spyOn(document, 'hidden', 'get').mockReturnValue(true);
  fetchPage.mockResolvedValueOnce(reply(examples.askAccepted, 202));
  const result = send();
  await vi.advanceTimersByTimeAsync(600000);
  expect(await result).toEqual(failed);
  expect(fetchPage).toHaveBeenCalledOnce();
});

it.each([400, 403, 404, 'stopped', 'failed', 'interrupted'])('ends the read immediately on %s', async status => {
  fetchPage.mockResolvedValueOnce(reply(examples.askAccepted, 202))
    .mockResolvedValueOnce(typeof status === 'number' ? reply({ error: 'gone' }, status) : reply({ status }));
  expect(await send()).toEqual(failed);
  expect(rejected).not.toHaveBeenCalled();
  expect(fetchPage).toHaveBeenCalledTimes(2);
});
