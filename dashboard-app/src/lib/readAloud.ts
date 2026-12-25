export interface VoiceSettings {
  provider: 'device' | 'deepgram';
  voice: string;
  voices: { id: string; name: string }[];
  key_stored: boolean;
  can_store_key: boolean;
  usable: boolean;
  daily_limit: number;
  used_today: number;
}

const path = '/conversation/voice';

export class VoiceError extends Error {
  constructor(public code: string, message: string) { super(message); }
}

async function request(url: string, signal: AbortSignal, method = 'GET', data?: object) {
  const response = await fetch(url, {
    signal: AbortSignal.any([signal, AbortSignal.timeout(method === 'POST' ? 45000 : 25000)]), method, cache: 'no-store',
    ...(data && { headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(data) }),
  });
  if (!response.ok) {
    const failure = (await response.json().catch(() => null))?.error;
    throw new VoiceError(response.status === 403 ? 'DENIED' : failure?.code,
      failure?.message || 'The voice is unavailable.');
  }
  return response;
}

export async function voiceSettings(signal: AbortSignal, patch?: object): Promise<VoiceSettings> {
  const response = patch ? await request('/settings/read-aloud', signal, 'PATCH', patch) : await request(path, signal);
  return response.json();
}

export async function remaining(id: number, from: number, signal: AbortSignal): Promise<string[]> {
  const response = await request(`${path}/${id}/pieces`, signal);
  return (await response.json()).pieces.slice(from);
}

type AudioPiece = { bytes: Blob; count: number };

// Created only inside a press. Unlock one detached element on Safari with a moment of silent PCM.
// A play event inside the chat would stop the reader itself.
export class VoicePlayer {
  private audio = new Audio();
  private cancel = new AbortController();
  private url = '';
  private finish?: () => void;
  piece = 0;

  constructor() {
    this.audio.src = 'data:audio/wav;base64,UklGRiYAAABXQVZFZm10IBAAAAABAAEAQB8AAEAfAAABAAgAZGF0YQIAAACAgA==';
    void this.audio.play().catch(() => {});
  }

  private async fetchPiece(body: object): Promise<AudioPiece | Error | null> {
    try {
      let response: Response;
      do {
        response = await request(path, this.cancel.signal, 'POST', body);
        if (this.cancel.signal.aborted || response.status === 204) return null;
      } while (response.status === 202);
      const total = response.headers.get('X-Voice-Pieces');
      const count = total === '-1' ? Infinity : Number(total);
      // Fetch checks the transfer. A proxy can remove the length or count compressed bytes.
      const bytes = await response.blob();
      if ((count !== Infinity && !Number.isSafeInteger(count)) || count < 1 || bytes.type !== 'audio/mpeg' ||
          !bytes.size) throw new Error();
      return { bytes, count };
    } catch (error) {
      // A failed lookahead is handled only when the playing piece has ended.
      return error instanceof Error ? error : new Error();
    }
  }

  async play(source: { reply_id: number } | { preview: true; voice: string }) {
    const audio = this.audio;
    const signal = this.cancel.signal;
    const fetchNext = (piece: number) => this.fetchPiece('reply_id' in source ? { ...source, piece } : source);
    let next = fetchNext(0);
    while (!signal.aborted) {
      const part = await next;
      if (signal.aborted || !part) return;
      if (part instanceof Error) throw part;
      this.url = URL.createObjectURL(part.bytes);
      audio.src = this.url;
      const played = new Promise<void>((resolve, reject) => {
        this.finish = audio.onended = () => resolve();
        audio.onerror = () => reject(new Error());
        audio.play().then(() => {
          if (!signal.aborted && this.piece + 1 < part.count) next = fetchNext(this.piece + 1);
        }, reject);
      });
      await played;
      if (signal.aborted) return;
      URL.revokeObjectURL(this.url);
      this.url = '';
      if (++this.piece >= part.count) return;
    }
  }

  stop() {
    this.cancel.abort();
    this.finish?.();
    this.audio.onended = this.audio.onerror = null;
    this.audio.pause();
    this.audio.removeAttribute('src');
    this.audio.load();
    if (this.url) URL.revokeObjectURL(this.url);
  }
}
