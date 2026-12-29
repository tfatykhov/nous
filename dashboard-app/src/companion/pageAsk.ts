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
      const response = await fetch('/conversation/messages/' + id + '/page-answer',
        { redirect: 'manual', signal: AbortSignal.any([signal, timeout]), cache: 'no-store' });
      if (response.status < 500) {
        if (!response.ok) return failed;
        const reply = await response.json();
        if (document.hidden) continue;
        if (reply.status === 'done' && typeof reply.text === 'string' && typeof reply.more === 'boolean')
          return { ok: true, data: { text: reply.text, more: reply.more } };
        if (reply.status !== 'running') return failed;
        delay = 300;
      }
    } catch { /* A broken read is safe to repeat. */ }
    await pause(Math.min(delay, end - Date.now()), signal);
  }
  return failed;
}

export async function askNous(
  surface: string, version: number, text: string, signal: AbortSignal,
  rejected: () => void,
): Promise<PageAnswer> {
  const body = JSON.stringify({ page: { surface, version, text }, client_id: crypto.randomUUID() });
  const end = Date.now() + 60000;
  // Send commits the owner's decision. Closing the frame cancels only the read.
  while (Date.now() < end) {
    try {
      const response = await fetch('/conversation/messages', {
        method: 'POST', headers: { 'Content-Type': 'application/json' }, body, redirect: 'manual',
        signal: AbortSignal.timeout(Math.max(0, Math.min(30000, end - Date.now()))),
      });
      if (response.status === 202) {
        const { id } = await response.json();
        if (!Number.isSafeInteger(id) || id <= 0) return failed;
        return answer(id, signal);
      }
      if (response.status < 500) {
        if (response.status >= 400 && !signal.aborted) rejected();
        const code = response.status;
        return { ok: false, code: code === 429 ? 'busy' : code === 403 || code === 404 ? 'unavailable'
          : code === 400 || code === 422 ? 'refused' : 'failed' };
      }
    } catch { /* Repeat the same client id if the acceptance was lost. */ }
    await pause(Math.min(2000, end - Date.now()));
  }
  return failed;
}
