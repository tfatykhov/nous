import { aloud } from './aloud.svelte';
import { spokenText } from './markdown';
import type { Message } from './talk.svelte';

const PREFERENCE = 'nous.chat.readReplies';
const WAIT_MS = 5 * 60_000;

interface Send {
  client?: string;
  reply?: number;
  until: number;
}

/** Only the preference survives a reload. Each press supersedes all earlier sends, even pending POSTs. */
export class ReadReplies {
  enabled = $state(false);
  private pending?: Send;
  private reading = 0;
  private media?: () => boolean;
  private returning = false;
  private timer = 0;
  private lock?: Promise<WakeLockSentinel | undefined>;

  get armed() { return !!this.pending; }

  enter(media: () => boolean) {
    try { this.enabled = localStorage.getItem(PREFERENCE) === 'on'; } catch { /* private browsing */ }
    this.media = media;
    if (!this.enabled) this.cancel();
    this.returning = !!this.pending;
    this.wake();
    return this.returning;
  }

  leave() {
    this.media = undefined;
    this.stop();
    this.wake();
  }

  toggle(on: boolean) {
    this.enabled = on;
    try { localStorage.setItem(PREFERENCE, on ? 'on' : 'off'); } catch { /* this visit only */ }
    if (on) aloud.prime();
    else this.cancel();
  }

  cancel() {
    this.pending = undefined;
    this.returning = false;
    this.stop();
    this.wake();
  }

  private stop() {
    if (aloud.automatic && this.reading === aloud.id) aloud.stop();
    this.reading = 0;
  }

  sent(client?: string) {
    if (!this.media) return;
    if (!this.enabled || aloud.device) {
      this.cancel();
      aloud.prime();
      return;
    }
    aloud.stop();
    aloud.prime();
    this.reading = 0;
    this.returning = false;
    this.pending = { client, until: Date.now() + WAIT_MS };
    this.wake();
    return this.pending;
  }

  // Cards and next steps share their client ids across devices. Only their own POST can name the reply.
  accepted(send: Send | string | undefined, id: number | undefined, messages: Message[]) {
    if (!send || !this.pending) return;
    if (typeof send === 'string' ? send !== this.pending.client : send !== this.pending) return;
    if (!id) return this.cancel();
    this.pending.reply = id;
    if (!this.returning) this.update(messages);
  }

  stopped(id: number) {
    if (this.pending?.reply === id || this.reading === id) this.cancel();
  }

  /** Called after a fresh conversation read, including every page of catch-up. */
  update(messages: Message[]) {
    if (!this.media || document.visibilityState === 'hidden') return;
    if (this.reading && messages.some(m => m.id === this.reading && m.status === 'stopped')) this.cancel();
    const send = this.pending;
    if (!send) return;
    if (!send.reply && send.client) {
      const own = messages.find(m => m.role === 'user' && m.client_id === send.client);
      if (own) send.reply = messages.find(m => m.role === 'assistant' && m.reply_to === own.id)?.id;
    }
    const reply = messages.find(m => m.role === 'assistant' && m.id === send.reply);
    if (!reply) return;
    const back = this.returning;
    this.returning = false;
    if (reply.status === 'running' && !reply.voice_ready) return;
    this.pending = undefined;
    if (back || (reply.status !== 'done' && reply.status !== 'running') ||
        (reply.status === 'done' && !spokenText(reply.parts).length) || this.media() || aloud.id) {
      return this.wake();
    }
    this.reading = reply.id;
    this.wake();
    void aloud.start(reply.id, [], true).finally(() => {
      if (this.reading === reply.id) this.reading = 0;
      this.wake();
    });
  }

  private wake() {
    clearTimeout(this.timer);
    const left = (this.pending?.until ?? 0) - Date.now();
    if (!this.media || (!this.reading && left <= 0)) {
      void this.lock?.then(lock => lock?.release()).catch(() => {});
      this.lock = undefined;
      return;
    }
    if (left > 0) this.timer = window.setTimeout(() => this.wake(), left);
    if (!this.lock && navigator.wakeLock) this.lock = this.requestLock();
  }

  private async requestLock() {
    try { return await navigator.wakeLock.request('screen'); } catch { return undefined; }
  }
}
