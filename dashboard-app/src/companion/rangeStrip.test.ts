import { readFileSync } from 'node:fs';
import { describe, it, expect } from 'vitest';
import { rangeStrip } from './rangeStrip';

// The file the server's check and the Android app read too (F128).
interface Case {
  name: string;
  row: Record<string, unknown>;
}
type Drawn = Case & { from: number; to: number; dot: number; tone: string };
const cases: { field: string; strips: Drawn[]; no_strip: Case[] } = JSON.parse(readFileSync('../tests/fixtures/a2ui/range-strip.json', 'utf-8'));

describe('rangeStrip', () => {
  it.each(cases.strips)('draws: $name', (c) => {
    const strip = rangeStrip(c.row[cases.field]);
    expect(strip?.tone).toBe(c.tone);
    for (const part of ['from', 'to', 'dot'] as const) expect(strip?.[part], part).toBeCloseTo(c[part], 3);
  });

  it.each(cases.no_strip)('no strip: $name', (c) => {
    expect(rangeStrip(c.row[cases.field])).toBeNull();
  });

  it('takes no number that is not finite', () => {
    for (const bad of [NaN, Infinity]) {
      expect(rangeStrip({ value: bad, low: 1 })).toBeNull();
      expect(rangeStrip({ value: 1, high: bad })).toBeNull();
    }
  });
});
