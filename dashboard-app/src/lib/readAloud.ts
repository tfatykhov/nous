import { apiRequest, type ApiAnswerError } from './api';

export type VoiceModel = 'flux' | 'aura-2';

export interface VoiceSettings {
  provider: 'device' | 'deepgram';
  voice: string;
  voices: { id: string; name: string; model: VoiceModel; accent?: string }[];
  key_stored: boolean;
  can_store_key: boolean;
  usable: boolean;
  daily_limit: number;
  used_today: number;
}

export class VoiceError extends Error {
  constructor(public code: string, message: string) { super(message); }
}

const within = (signal: AbortSignal, ms: number) => AbortSignal.any([signal, AbortSignal.timeout(ms)]);

function refused(status: number | undefined, body: unknown): VoiceError {
  const failure = (body as { error?: { code: string; message: string } } | null | undefined)?.error;
  return new VoiceError(status === 403 ? 'DENIED' : failure?.code ?? '', failure?.message || 'The voice is unavailable.');
}

function known(error: unknown): never {
  const { status, body } = error as ApiAnswerError;
  throw status === undefined ? error : refused(status, body);
}

export async function voiceSettings(signal: AbortSignal, patch?: object): Promise<VoiceSettings> {
  return (patch
    ? apiRequest<VoiceSettings>('/settings/read-aloud', 'PATCH', patch, within(signal, 25000))
    : apiRequest<VoiceSettings>('/conversation/voice', 'GET', undefined, within(signal, 25000))).catch(known);
}

export async function remaining(id: number, from: number, signal: AbortSignal): Promise<string[]> {
  const path = `/conversation/voice/${id}/pieces`;
  return (await apiRequest<{ pieces: string[] }>(path, 'GET', undefined, within(signal, 25000)).catch(known)).pieces.slice(from);
}

/** The one request here whose answer is sound: apiRequest reads JSON only (tests/test_dashboard_writes.py names it). */
async function sound(body: object, signal: AbortSignal): Promise<Response> {
  const response = await fetch('/conversation/voice', {
    method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body),
    cache: 'no-store', signal: within(signal, 45000),
  });
  if (!response.ok) throw refused(response.status, await response.json().catch(() => null));
  return response;
}

type AudioPiece = { bytes: Blob; count: number };

// Flux needs up to nine seconds for a long sentence, longer than a short one before it plays.
const AHEAD = 3;

// Unlock one detached element during the gesture on Safari with a moment of silent PCM.
// A play event inside the chat would stop the reader itself.
export class VoicePlayer {
  private audio: HTMLAudioElement;
  private cancel = new AbortController();
  private url = '';
  private finish?: () => void;
  piece = 0;

  constructor(audio?: HTMLAudioElement) {
    this.audio = audio ?? new Audio();
    if (!audio) void VoicePlayer.unlock(this.audio).catch(() => {});
  }

  static unlock(audio: HTMLAudioElement) {
    audio.src = 'data:audio/wav;base64,UklGRiYAAABXQVZFZm10IBAAAAABAAEAQB8AAEAfAAABAAgAZGF0YQIAAACAgA==';
    return audio.play();
  }

  private async fetchPiece(body: object): Promise<AudioPiece | Error | null> {
    try {
      let response: Response;
      do {
        response = await sound(body, this.cancel.signal);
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
    const queue = [fetchNext(0)];
    while (!signal.aborted) {
      const part = await queue.shift();
      if (signal.aborted || !part) return;
      if (part instanceof Error) throw part;
      this.url = URL.createObjectURL(part.bytes);
      audio.src = this.url;
      const played = new Promise<void>((resolve, reject) => {
        this.finish = audio.onended = () => resolve();
        audio.onerror = () => reject(new Error());
        audio.play().then(() => {
          while (!signal.aborted && queue.length < AHEAD && this.piece + queue.length + 1 < part.count) {
            queue.push(fetchNext(this.piece + queue.length + 1));
          }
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
