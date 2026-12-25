// Manual reading defaults to the installed voice. Automatic reading uses Deepgram only.
import { remaining, VoiceError, VoicePlayer, voiceSettings, type VoiceSettings } from '../lib/readAloud';

const LONGEST = 160; // characters in one go, 14 seconds at most with a voice of Windows: some voices stop after about 15
const VOICES_MS = 2000; // the list of voices is empty until the browser has read it
const DEAD_MS = 60_000; // a voice that has died tells neither an end nor an error; one piece never takes this long

const NO_VOICE = 'This device has no English voice installed.';
const ANDROID = 'Read aloud works in the Nous app on this device.';
const BLOCKED = 'This browser blocked sound. Press Read aloud to try again.';
const FAILED = 'Reading aloud did not work. Try again.';

/** A browser on Android does not say for certain which voice is used. On a tablet it can call itself Linux. */
function onAndroid(): boolean {
  const { userAgent } = navigator;
  return /Android/i.test(userAgent) || (/Linux/i.test(userAgent) && !!globalThis.matchMedia?.('(pointer: coarse)').matches);
}

/** `text` in pieces that end with a sentence, or between words where a sentence is too long. */
export function pieces(text: string): string[] {
  const out: string[] = [];
  let piece = '';
  for (let { segment } of new Intl.Segmenter('en', { granularity: 'sentence' }).segment(text)) {
    if (piece.length + segment.length > LONGEST) {
      out.push(piece);
      piece = '';
    }
    while (segment.length > LONGEST) {
      const space = segment.lastIndexOf(' ', LONGEST);
      const end = space > 0 ? space : LONGEST;
      out.push(segment.slice(0, end));
      segment = segment.slice(end);
    }
    piece += segment;
  }
  return [...out, piece].map((s) => s.trim()).filter(Boolean);
}

async function englishVoice(speech: SpeechSynthesis): Promise<SpeechSynthesisVoice | undefined> {
  if (!speech.getVoices().length) {
    await new Promise((resolve) => {
      speech.addEventListener('voiceschanged', resolve, { once: true });
      setTimeout(resolve, VOICES_MS);
    });
  }
  return speech.getVoices().find((voice) => voice.localService === true && /^en(?:[-_]|$)/i.test(voice.lang));
}

class Aloud {
  /** The reply that is being read; 0 is none. */
  id = $state(0);
  /** Why the reply `of` is not read. It stays until the next press, or until the chat clears it. */
  note = $state({ of: 0, text: '' });

  private run = 0; // a callback of an older reading changes nothing
  private dead = 0;
  private saying: SpeechSynthesisUtterance | undefined; // held, or the browser can drop it before its end

  private audio?: HTMLAudioElement;
  private blocked = false;
  autoNote = $state('');
  automatic = false;
  private choice = $state.raw<VoiceSettings>();
  waiting = $state(0);
  private finish?: (texts: string[]) => void;

  get device() { return this.choice?.provider === 'device'; }

  get cloud() {
    return this.choice?.provider === 'deepgram';
  }

  // A gesture unlocks this element for the visit, including a reply that takes minutes.
  prime() {
    if (this.id || !this.cloud) return;
    this.blocked = false;
    const audio = this.audio ??= new Audio();
    const run = this.run;
    void VoicePlayer.unlock(audio).catch((error) => {
      if (run !== this.run || error?.name !== 'NotAllowedError') return;
      this.blocked = true;
      this.autoNote ||= BLOCKED;
    });
  }

  get live() {
    return this.choice?.provider === 'deepgram' && this.choice.usable;
  }

  finished(texts: string[]) {
    this.waiting = 0;
    this.finish?.(texts);
    this.finish = undefined;
  }

  private preferences?: AbortController;
  private player?: VoicePlayer;
  private resume?: AbortController;

  // Load on entering chat so a press can start the audio element inside the user gesture.
  // The last choice stays until the new one is here, or the switch would vanish on every return.
  open() {
    this.preferences?.abort();
    const controller = this.preferences = new AbortController();
    void voiceSettings(controller.signal).then((settings) => {
      if (!controller.signal.aborted) this.choice = settings;
    }).catch(() => {});
  }

  close(keepAudio = false) {
    this.preferences?.abort();
    this.choice = undefined;
    this.stop();
    if (!keepAudio) this.audio = undefined;
    this.autoNote = '';
  }

  async start(id: number, texts: string[], automatic = false): Promise<void> {
    if (automatic) {
      if (!this.cloud || this.blocked || this.id) return;
      if (!this.live) {
        const choice = this.choice!;
        this.autoNote ||= choice.used_today >= choice.daily_limit ? "Today's read aloud limit has been reached."
          : choice.key_stored ? 'Nous cannot open the stored key.' : 'Add a Deepgram key in Settings.';
        return;
      }
    }
    this.stop();
    this.clear();
    if (!automatic && this.live) this.prime();
    this.automatic = automatic;
    const run = this.run;
    this.id = id;
    if (this.choice?.provider === 'deepgram') {
      if (this.choice.usable) {
        try {
          this.player = new VoicePlayer(this.audio);
          await this.player.play({ reply_id: id });
          if (run === this.run) this.stop();
          return;
        } catch (error) {
          if (run !== this.run) return;
          if ((error as { name?: string } | null)?.name === 'NotAllowedError') {
            if (!automatic) return this.end(id, BLOCKED);
            this.autoNote ||= BLOCKED;
            return this.stop();
          }
          if (automatic) {
            this.autoNote ||= error instanceof VoiceError ? error.message : 'Deepgram stopped. Press Read aloud to try again.';
            return this.stop();
          }
          const from = this.player?.piece ?? 0;
          this.player?.stop();
          this.player = undefined;
          if (error instanceof VoiceError && ['DENIED', 'CHAT_OFF', 'REPLY_UNAVAILABLE'].includes(error.code)) {
            return this.end(id, error.message);
          }
          if (!(error instanceof VoiceError && error.code === 'DEVICE_VOICE')) {
            const reason = error instanceof VoiceError ? error.message : 'Deepgram stopped.';
            this.note = { of: id, text: reason + ' Using the device voice.' };
          }
          // A press while writing has no final local text. The normal chat feed supplies it.
          if (!texts.length) {
            this.waiting = id;
            texts = await new Promise<string[]>((resolve) => { this.finish = resolve; });
            if (run !== this.run) return;
          }
          if (from > 0) {
            this.resume = new AbortController();
            try {
              const rest = await remaining(id, from, this.resume.signal);
              if (run !== this.run) return;
              if (!rest.length) { // every piece was heard, only the look ahead for one more failed
                this.note = { of: 0, text: '' };
                return this.stop();
              }
              texts = rest;
            } catch (problem) {
              if (run !== this.run) return;
              if (problem instanceof VoiceError && ['DENIED', 'CHAT_OFF', 'REPLY_UNAVAILABLE'].includes(problem.code)) {
                return this.end(id, problem.message);
              }
            }
            if (run !== this.run) return;
          }
        }
      } else {
        this.note = { of: id, text: 'Deepgram is unavailable. Using the device voice.' };
      }
    }
    const speech = globalThis.speechSynthesis as SpeechSynthesis | undefined;
    if (onAndroid()) return this.end(id, ANDROID);
    if (!speech) return this.end(id, NO_VOICE);
    const voice = await englishVoice(speech);
    if (run !== this.run) return;
    if (!voice) return this.end(id, NO_VOICE);

    const queue = texts.flatMap(pieces);
    const next = () => {
      if (run !== this.run) return;
      clearTimeout(this.dead);
      const words = queue.shift();
      if (words === undefined) return this.stop();
      const saying = new SpeechSynthesisUtterance(words);
      saying.voice = voice;
      saying.lang = voice.lang;
      saying.onend = next;
      const failed = () => {
        if (run === this.run) this.end(id, FAILED);
      };
      saying.onerror = failed;
      this.dead = window.setTimeout(failed, DEAD_MS);
      this.saying = saying;
      speech.speak(saying);
    };
    next();
  }

  stop(): void {
    this.run += 1;
    clearTimeout(this.dead);
    if (!this.id) return;
    this.id = 0;
    this.automatic = false;
    this.finished([]);
    this.player?.stop();
    this.player = undefined;
    this.resume?.abort();
    this.resume = undefined;
    if (this.saying) speechSynthesis.cancel();
    this.saying = undefined;
  }

  clear(): void {
    this.note = { of: 0, text: '' };
  }

  private end(id: number, why: string): void {
    this.stop();
    this.note = { of: id, text: why };
  }
}

export const aloud = new Aloud();
