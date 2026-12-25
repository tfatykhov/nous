import { describe, it, expect } from 'vitest';
import { readFileSync } from 'node:fs';
import { join } from 'node:path';
import { parseBlocks, styleBlocks } from './lib/testing/css';

// The dashboard raises the selected pill. The companion uses the same tokens with a flat, quiet fill.

const SELECTED: [string, string][] = [
  ['lib/ui/SubNav.svelte', '.subnav-link.active'],
  ['views/work/SessionList.svelte', '.seg button.on'],
  ['lib/ui/FilterBar.svelte', '.filter-btn.active'],
  ['views/Retrieval.svelte', '.chip-btn.on'],
  ['companion/Companion.svelte', '.chip.active'],
  ['companion/Companion.svelte', '.places a.active'],
];

const rule = (file: string, sel: string) => parseBlocks(styleBlocks(readFileSync(join(__dirname, file), 'utf-8'))).get(sel);

describe('the selected pill uses each surface’s tab tokens', () => {
  it.each(SELECTED)('%s %s', (file, sel) => {
    expect(rule(file, sel), `${file} ${sel}`).toMatchObject({
      background: 'var(--tab-active-bg)',
      color: 'var(--text)',
      'font-weight': '600',
      'box-shadow': 'var(--tab-active-shadow)',
    });
    expect(JSON.stringify(rule(file, sel))).not.toMatch(/--accent\b|--accent-glow|--accent-dim/);
  });

  it('a pill group sitting inside a white card has a tinted track, so the white pill shows (Retrieval)', () => {
    expect(rule('views/Retrieval.svelte', '.filters')).toMatchObject({ background: 'var(--wash)' });
  });
});
