import { apiRequest, type ApiAnswerError } from '../lib/api';

// Page questions are never put in the chat composer's unsent queue or its automatic reader.
export type PageAnswer =
  | { ok: true; data: { text: string; more: boolean } }
  | { ok: false; code: 'failed' | 'busy' | 'refused' | 'unavailable' };

export function questionText(value: unknown) {
  if (typeof value !== 'string') return null;
  const text = value.replace(/^[ \n]+|[ \n]+$/g, '');
  if (!text || text.length > 500 || text.startsWith('/') || text.split('\n').length > 10) return null;
  for (const c of text) {
    if (c !== '\n' && c !== '\u200d' && /[\p{Cc}\p{Cf}\p{Zl}\p{Zp}\p{Co}\p{Cs}]/u.test(c)) return null;
  }
  return text;
}

function pause(ms: number, signal?: AbortSignal, hidden = false): Promise<void> {
  return new Promise(resolve => {
    const timer = setTimeout(end, ms);
    function end() {
      clearTimeout(timer);
      signal?.removeEventListener('abort', end);
      document.removeEventListener('visibilitychange', end);
      resolve();
    }
    signal?.addEventListener('abort', end);
    if (hidden) document.addEventListener('visibilitychange', end);
    if (signal?.aborted) end();
  });
}

const failed = { ok: false, code: 'failed' } as const;

async function answer(id: number, signal: AbortSignal): Promise<PageAnswer> {
  const end = Date.now() + 600000;
  while (!signal.aborted && Date.now() < end) {
    if (document.hidden) {
      await pause(end - Date.now(), signal, true);
      continue;
    }
    let delay = 2000;
    try {
      const timeout = AbortSignal.timeout(Math.max(0, Math.min(30000, end - Date.now())));
      const reply = await apiRequest<{ status: string; text?: string; more?: boolean }>(
        `/conversation/messages/${id}/page-answer`, 'GET', undefined, AbortSignal.any([signal, timeout]),
      );
      if (document.hidden) continue;
      if (reply?.status === 'done' && typeof reply.text === 'string' && typeof reply.more === 'boolean')
        return { ok: true, data: { text: reply.text, more: reply.more } };
      if (reply?.status !== 'running') return failed;
      delay = 300;
    } catch (error) {
      const status = (error as ApiAnswerError).status;
      if (status !== undefined && status < 500) return failed;
    }
    await pause(Math.min(delay, end - Date.now()), signal);
  }
  return failed;
}

export async function askNous(
  surface: string, version: number, text: string, signal: AbortSignal,
  rejected: () => void,
): Promise<PageAnswer> {
  const body = { page: { surface, version, text }, client_id: crypto.randomUUID() };
  const end = Date.now() + 60000;
  // Send commits the owner's decision. Closing the frame cancels only the read.
  while (Date.now() < end) {
    try {
      const timeout = AbortSignal.timeout(Math.max(0, Math.min(30000, end - Date.now())));
      const reply = await apiRequest<{ id: number }>('/conversation/messages', 'POST', body, timeout);
      if (!Number.isSafeInteger(reply?.id) || reply.id <= 0) return failed;
      return answer(reply.id, signal);
    } catch (error) {
      const code = (error as ApiAnswerError).status;
      if (code !== undefined && code < 500) {
        if (code >= 400 && !signal.aborted) rejected();
        return { ok: false, code: code === 429 ? 'busy' : code === 403 || code === 404 ? 'unavailable'
          : code === 400 || code === 422 ? 'refused' : 'failed' };
      }
    }
    await pause(Math.min(2000, end - Date.now()));
  }
  return failed;
}
