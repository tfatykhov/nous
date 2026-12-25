// Read aloud: the one voice of the companion. It reads a finished reply with an English voice that is installed on this
// device, never with one from the network, and starts only by a press. What it says is `spokenText` in markdown.ts.

const LONGEST = 160; // characters in one go, 14 seconds at most with a voice of Windows: some voices stop after about 15
const VOICES_MS = 2000; // the list of voices is empty until the browser has read it
const DEAD_MS = 60_000; // a voice that has died tells neither an end nor an error; one piece never takes this long

const NO_VOICE = 'This device has no English voice installed.';
const ANDROID = 'Read aloud works in the Nous app on this device.';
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

  async start(id: number, texts: string[]): Promise<void> {
    this.stop();
    this.clear();
    const run = this.run;
    const speech = globalThis.speechSynthesis as SpeechSynthesis | undefined;
    if (onAndroid()) return this.end(id, ANDROID);
    if (!speech) return this.end(id, NO_VOICE);
    this.id = id;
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
    this.saying = undefined;
    speechSynthesis.cancel();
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
