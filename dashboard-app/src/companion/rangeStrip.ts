// F128: where a usual-range strip draws its band and its dot. Pure numbers: tests/fixtures/a2ui/range-strip.json holds
// the server, the web and the Android app to the same answers.
import { isFiniteNumber, normalizeTone, type Tone } from './chart';

/** Fractions of the strip's width, 0 at the left. */
export interface RangeStrip {
  from: number;
  to: number;
  dot: number;
  tone: Tone;
}

/** The strip of one row's `{value, low?, high?, tone?}`, or null when the numbers do not make one: a refresh writes
 *  rows that nobody checked. */
export function rangeStrip(band: unknown): RangeStrip | null {
  if (typeof band !== 'object' || band === null) return null;
  const { value, low, high, tone } = band as Record<string, unknown>;
  const limits = [low, high].filter((v) => v !== undefined);
  if (!isFiniteNumber(value) || !limits.length || !limits.every(isFiniteNumber)) return null;
  if (isFiniteNumber(low) && isFiniteNumber(high) && low > high) return null;
  const min = Math.min(value, ...limits);
  const spread = Math.max(value, ...limits) - min;
  if (!Number.isFinite(spread)) return null;
  // Room of 0.15 of the spread at each side.
  const x = (v: number) => (spread === 0 ? 0.5 : ((v - min) / spread + 0.15) / 1.3);
  return {
    from: isFiniteNumber(low) ? x(low) : 0,
    to: isFiniteNumber(high) ? x(high) : 1,
    dot: x(value),
    tone: normalizeTone(tone),
  };
}
