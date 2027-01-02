import { describe, it, expect, vi, afterEach } from 'vitest';
import { render, screen, cleanup, waitFor, fireEvent } from '@testing-library/svelte';
import { readFileSync } from 'node:fs';
import { join } from 'node:path';
import Retrieval from './Retrieval.svelte';
import { ROOT_SEL, block, parseBlocks, styleBlocks } from '../lib/testing/css';

// Retrieval on the paper look: the disposition palette is tokens (four hue families, position stays authoritative),
// the count on a funnel segment reads --seg-ink, and the notation glyphs are words; the <details> groups keep the
// browser's own disclosure marker. Every value below is made up.
const PAPER = block(parseBlocks(readFileSync(join(__dirname, '..', 'app.css'), 'utf-8')), ROOT_SEL, 50);
const SRC = readFileSync(join(__dirname, 'Retrieval.svelte'), 'utf-8');

/** The dispositions in segment order. */
const DISPOSITIONS = ['rendered', 'returned_to_script', 'sliced_off', 'budget_truncated', 'below_floor', 'filter_dropped',
  'deduped', 'grouped', 'superseded', 'replaced_at_merge', 'f071_excluded', 'type_excluded', 'unaccounted'];
// `grouped` shares the dedup token (Retrieval.svelte DISPOSITION_META).
const token = (d: string) => `--disp-${(d === 'grouped' ? 'deduped' : d).replace(/_/g, '-')}`;

const QUERY = 'q'.repeat(1000);
const T = new Date().toISOString();
const counts = Object.fromEntries(DISPOSITIONS.map((d, i) => [d, i + 1]));
const ENTRY = {
  id: 'r-1', session_id: 's-1', turn_number: 3, trace_id: null, timestamp: T, path: 'pipeline', query: QUERY,
  duration_ms: 1200, legs: [], excluded_types: [], n_candidates: 91, n_rendered: 1, n_expansions: 3,
  disposition_counts: counts, truncated: false, has_candidates: true,
};
const LIST = {
  entries: [ENTRY], disposition_totals: counts, count: 1, sampled_count: 1,
  leg_totals: { vector: { attempted: 1, returned: 4, deduped: 0, dropped: 0, errors: 0 } },
};
const candidate = (d: string, i: number) => ({
  id: `c-${i}`, type: 'fact', entry_leg: 'vector', entry_score: 0.62, entry_rank: i, snippet: `snippet ${i}`,
  mutations: d === 'replaced_at_merge' ? [{ stage: 'merge', score_before: 0.62, score_after: 0.55, reason: null }] : [],
  final_rank: null, disposition: d, disposition_stage: d === 'rendered' ? null : 'merge', restored_from: null,
});
const expansion = (seed: string, neighbour: string) => ({
  seed_id: seed, seed_type: 'fact', seed_score: 0.8, neighbor_id: neighbour, neighbor_type: 'episode', stage: 'graph',
  hop: 1, edge_relation: 'supports', edge_weight: 0.5, extraction_method: 'heuristic', path_strength: 0.4, won_best_path: true,
});
const DETAIL = {
  ...ENTRY,
  candidates_by_disposition: Object.fromEntries(DISPOSITIONS.map((d, i) => [d, [candidate(d, i)]])),
  // Three seeds; n-1 is reached from two of them.
  expansions: [expansion('seed-a', 'n-1'), expansion('seed-b', 'n-1'), expansion('seed-c', 'n-2')],
};

function install(sent: unknown = { reason: 'not_found' }, detail = DETAIL) {
  vi.stubGlobal('fetch', vi.fn(async (url: string) => {
    const body = url.endsWith('/sent') ? sent : url.startsWith('/dashboard/retrieval/') ? detail : url.startsWith('/dashboard/retrieval') ? LIST : null;
    if (!body) return { ok: false, status: 404, json: async () => ({}) } as Response;
    return { ok: true, status: 200, json: async () => body } as Response;
  }));
}

async function openDetail(container: HTMLElement) {
  await waitFor(() => expect(container.querySelector('button.rrow')).not.toBeNull());
  await fireEvent.click(container.querySelector('button.rrow')!);
  const found = await screen.findByText('How it was found');
  expect(found.parentElement?.hasAttribute('open')).toBe(false);
  await fireEvent.click(found);
  await screen.findByRole('heading', { name: 'Candidates' });
}

afterEach(() => { cleanup(); vi.unstubAllGlobals(); });

describe('Retrieval on the paper look', () => {
  it('the legend names all thirteen dispositions in segment order, each dot a --disp token', async () => {
    install();
    const { container } = render(Retrieval);
    await waitFor(() => expect(container.querySelectorAll('.disp-legend li:not(.fam-sep)')).toHaveLength(13));
    const items = Array.from(container.querySelectorAll('.disp-legend li:not(.fam-sep)'));
    expect(items.map((li) => li.querySelector('.k')?.textContent)).toEqual(DISPOSITIONS);
    expect(items.map((li) => li.querySelector('.dot')?.getAttribute('style'))).toEqual(DISPOSITIONS.map((d) => `background: var(${token(d)});`));
    const segs = Array.from(container.querySelectorAll('.funnel-seg'));
    expect(segs).toHaveLength(13);
    for (const [i, s] of segs.entries()) expect(s.getAttribute('style'), DISPOSITIONS[i]).toContain(`background: var(${token(DISPOSITIONS[i])})`);
    // The count sits on the bar in --seg-ink (white on paper, every fill is 4.5:1 or more against it).
    expect(container.querySelectorAll('.funnel-seg .seg-label')).toHaveLength(12);
    expect(styleBlocks(SRC)).toMatch(/\.seg-label \{[^}]*color: var\(--seg-ink\);/);
  });

  it('every disposition token is declared, and an unknown disposition falls back to replaced-at-merge', () => {
    for (const d of DISPOSITIONS) expect(PAPER[token(d)], d).toMatch(/^#[0-9a-f]{6}$/);
    expect(SRC).toContain("return DISPOSITION_META[d]?.color ?? 'var(--disp-replaced-at-merge)';");
  });

  it('the row says how many reached the model in words; no arrow, no multiplication sign, no triangle', async () => {
    install();
    const { container } = render(Retrieval);
    await waitFor(() => expect(container.querySelector('.rbar-n')).not.toBeNull());
    // The same words as the funnel's accessible name ("N of M candidates reached the model").
    expect(container.querySelector('.rbar-n')?.textContent?.replace(/\s+/g, ' ').trim()).toBe('1 of 91 reached the model');
    await openDetail(container);
    const text = document.body.textContent ?? '';
    expect(text).not.toMatch(/[→←×▸▾]/);
    expect(text).toContain('2 seeds');
    const mut = container.querySelector('.mut')!;
    expect(mut.textContent?.trim()).toBe('to 0.550');
    expect(mut.getAttribute('title')).toBe('merge: from 0.620 to 0.550');
  });

  it('the groups are native <details>: their summaries are keyboard-operable and keep the browser\'s marker', async () => {
    install();
    const { container } = render(Retrieval);
    await openDetail(container);
    const summaries = Array.from(container.querySelectorAll('.found details > summary'));
    expect(summaries.length).toBe(13 + 3); // a group per disposition, one per seed
    for (const s of summaries) expect(s.classList.contains('disp-head') || s.classList.contains('seed-head')).toBe(true);
    const css = styleBlocks(SRC);
    expect(css).not.toMatch(/details-marker|content: '[^']/);
    // A summary laid out as flex loses its marker: the row inside is the flex box, the summary stays a list item.
    expect(css).not.toMatch(/\.disp-head, \.seed-head \{[^}]*display: flex/);
    expect(css).toMatch(/\.sum-row \{[^}]*display: inline-flex/);
    // The disposition badge's border is a color-mix, not a hex alpha suffix.
    expect(container.querySelector('.disp-badge')?.getAttribute('style')).toContain('border-color: color-mix(in srgb, var(--disp-rendered) 33.3%, transparent)');
  });

  it('a 1,000-character query renders as text and wraps in the detail', async () => {
    install();
    const { container } = render(Retrieval);
    await openDetail(container);
    expect(container.querySelector('.detail-query')?.textContent).toBe(QUERY);
    expect(styleBlocks(SRC)).toMatch(/\.detail-query \{[^}]*overflow-wrap: anywhere;/);
    expect(SRC).not.toContain('{@html');
  });

  it('on paper, a memory-type chip\'s text is its colour mixed 70% with the ink: 4.5:1 or more on the chip', () => {
    const rgb = (h: string) => [1, 3, 5].map((i) => parseInt(h.slice(i, i + 2), 16));
    const lum = (c: number[]) => {
      const [r, g, b] = c.map((v) => { const s = v / 255; return s <= 0.03928 ? s / 12.92 : ((s + 0.055) / 1.055) ** 2.4; });
      return 0.2126 * r + 0.7152 * g + 0.0722 * b;
    };
    const ratio = (a: number[], b: number[]) => { const [x, y] = [lum(a), lum(b)].sort((p, q) => q - p); return (x + 0.05) / (y + 0.05); };
    const ink = rgb(PAPER['--text']);
    for (const k of ['fact', 'episode', 'decision', 'procedure', 'chunk', 'censor']) {
      const mixed = rgb(PAPER[`--${k}-color`]).map((v, i) => 0.7 * v + 0.3 * ink[i]);
      expect(ratio(mixed, rgb(PAPER['--surface-hover'])), k).toBeGreaterThanOrEqual(4.5);
      expect(SRC).toMatch(new RegExp(`\\.chip\\.t-${k}\\s*\\{ color: color-mix\\(in srgb, var\\(--${k}-color\\) 70%, var\\(--text\\)\\);`));
    }
  });

  it('source contract: the badge rules read the badge tokens; no colour literal anywhere in the file', () => {
    const css = styleBlocks(SRC);
    expect(css).toContain('.badge-good { background: var(--badge-good-bg); color: var(--ok-text); }');
    expect(css).toContain('.badge-bad  { background: var(--badge-bad-bg); color: var(--err-text); }');
    expect(SRC).not.toMatch(/#[0-9a-fA-F]{3,8}\b|rgba?\(/);
  });

  it('the counts and node names of the expansion are ink: --text, a declared token (they named the undeclared --fg)', () => {
    const rules = parseBlocks(styleBlocks(SRC));
    expect(rules.get('.xsummary strong')).toMatchObject({ color: 'var(--text)' });
    expect(rules.get('.seed-label')).toMatchObject({ color: 'var(--text)' });
    expect(rules.get('.nbr-label')).toMatchObject({ color: 'var(--text)' });
    const ROOT = block(parseBlocks(readFileSync(join(__dirname, '..', 'app.css'), 'utf-8')), ROOT_SEL, 50);
    expect(ROOT['--text']).toBeDefined();
    expect(ROOT['--fg']).toBeUndefined();
    expect(styleBlocks(SRC)).not.toContain('var(--fg)');
  });

  it('source contract (jsdom cannot lay out; the 390 px overflow check in the screenshot round is the proof): the header may wrap, and the split\'s cards have min-width: 0', () => {
    const css = styleBlocks(SRC);
    expect(css).toMatch(/\.view-head \{[^}]*flex-wrap: wrap;/);
    expect(css).toContain('.split > * { min-width: 0; }');
  });

  it('source contract (jsdom cannot lay out; the 390 px captures are the proof): under 640 px the funnel bar has a grid row of its own, row metadata wraps by item, a summary row is baseline-aligned', () => {
    const css = styleBlocks(SRC);
    // Squeezed between the two headline numbers, the bar had no width left at 390 px.
    expect(css).toMatch(/@media \(max-width: 640px\) \{[^@]*\.funnel \{[^}]*grid-template-areas: "in out" "bar bar";/);
    expect(css).toMatch(/\.funnel-track \{ grid-area: bar; \}/);
    expect(css).toMatch(/\.rrow-meta \{[^}]*flex-wrap: wrap;/);
    expect(css).toMatch(/\.rrow-meta > \* \{ white-space: nowrap; \}/);
    // A summary's marker aligns with the first line of its row (the row's baseline), not the middle of a wrapped row.
    expect(css).not.toMatch(/\.sum-row \{[^}]*vertical-align: middle/);
  });
});

const note = 'snippet 0 <script>alert(1)</script> ' + 'long'.repeat(170) + ' last word';
const sent = {
  call: { id: 'synthetic', model: 'test-model', started_at: T, purpose: 'chat', input_total: 2048 },
  sections: [
    { name: 'identity', memory: false, text: '## Identity\nA helper\n\n', tokens_est: 6, block: 0 },
    { name: 'relevant_facts', memory: true, text: '## Relevant Facts\n- ' + note, tokens_est: 120, block: 0 },
  ],
  blocks: {
    messages: [JSON.stringify({ role: 'user', content: 'First line\nSecond line [base64 1024 bytes]' })],
    tools: ['tool definitions'],
    response: ['[REDACTED] reply [truncated 300 chars]'],
  },
  result: null,
};

describe('Stored retrieval text', () => {
  it('separates a wider comparison from the notes in the answer', async () => {
    install({ ...sent, pickers: [
      { way: 'usual', mode: 'on', model: 'small', candidates: 40, picks: 1, elapsed_ms: 40, picker_ms: 33,
        outcome: 'ok', search: [{ mode: 'on', fact_id: 'f', note: 'Note' }] },
      { way: 'wide', mode: 'shadow', model: 'desk/model', candidates: 200, picks: 1, elapsed_ms: 4010, picker_ms: 3900,
        outcome: 'ok', search: [{ mode: 'shadow', fact_id: 'f', note: 'Note' }] },
    ] });
    render(Retrieval);
    await fireEvent.click(await screen.findByRole('button', { name: /reached the model/ }));
    const group = (await screen.findByText('Wider memory choice')).closest('p')!;
    expect(group.textContent).toContain('desk/model');
    expect(group.textContent).toContain('4010 ms total');
    expect(screen.getByText('would have been added, through search')).toBeTruthy();
    expect(screen.getByText('added through search')).toBeTruthy();
    await fireEvent.click(screen.getByRole('button', { name: 'Final text' }));
    expect(screen.queryByText('Wider memory choice')).toBeNull();
  });

  it.each([
    ['shadow', 'would be marked'],
    ['on', 'may have changed'],
  ])('explains the %s warning outside the recorded request', async (mode, label) => {
    install({ ...sent, note_marks: [{ mode, fact_id: 'f', note: 'Old price', life: 'months', age: 129 }] });
    render(Retrieval);
    await fireEvent.click(await screen.findByRole('button', { name: /reached the model/ }));
    const summary = (await screen.findByText(label)).closest('summary')!;
    expect(summary.textContent).toContain('Old price');
    await fireEvent.click(summary);
    expect(screen.getByText('Good for months, 129 days old')).toBeTruthy();
    await fireEvent.click(screen.getByRole('button', { name: 'Final text' }));
    expect(screen.queryByText(label)).toBeNull();
  });

  it.each([
    ['shadow', 'would have been added, forgotten note'],
    ['on', 'forgotten'],
  ])('labels %s forgotten notes without including the mark in Final text', async (mode, label) => {
    install({ ...sent, forgotten: [{ mode, fact_id: 'f', note: 'Old note' }] });
    render(Retrieval);
    await fireEvent.click(await screen.findByRole('button', { name: /reached the model/ }));
    expect((await screen.findByText(label)).closest('p')?.textContent).toContain('Old note');
    await fireEvent.click(screen.getByRole('button', { name: 'Final text' }));
    expect(screen.queryByText(label)).toBeNull();
  });

  it.each([
    ['shadow', 'would have been added, through a dream'],
    ['on', 'added through a dream'],
  ])('keeps %s situations separate from the request', async (mode, label) => {
    install({ ...sent, dreams: [{ mode, fact_id: 'f', note: 'True note', situation: '<img> imaginary' }] });
    const { container } = render(Retrieval);
    await fireEvent.click(await screen.findByRole('button', { name: /reached the model/ }));
    const summary = (await screen.findByText(label)).closest('summary')!;
    expect(summary.textContent).toContain('True note');
    expect(summary.closest('details')!.open).toBe(false);
    await fireEvent.click(summary);
    expect(summary.closest('details')!.textContent).toContain('<img> imaginary');
    expect(container.querySelector('.sent img')).toBeNull();
    await fireEvent.click(screen.getByRole('button', { name: 'Final text' }));
    expect(container.querySelector('.sent')!.textContent).not.toContain('imaginary');
  });

  it('loads only on open, shows complete escaped memory, and jumps from the candidate', async () => {
    install(sent);
    const { container } = render(Retrieval);
    const row = await screen.findByRole('button', { name: /reached the model/ });
    expect(vi.mocked(fetch).mock.calls.some(([url]) => String(url).endsWith('/sent'))).toBe(false);
    await fireEvent.click(row);
    const memory = await screen.findByRole('button', { name: 'Memory only' });
    expect(memory.getAttribute('aria-pressed')).toBe('true');
    expect(container.querySelector('.sent details[open] pre')?.textContent).toContain(note);
    expect(container.querySelector('.sent script')).toBeNull();
    expect(container.querySelector('.sent')?.textContent).not.toContain('A helper');
    expect(container.querySelector('.found')?.hasAttribute('open')).toBe(false);
    expect(container.querySelector('.sent a')?.getAttribute('href')).toContain('model-calls/c/synthetic');
    await fireEvent.click(container.querySelector('.jump')!);
    expect(container.querySelector('.sent mark')?.textContent).toBe('snippet 0');
  });

  it('shows final text in order with tools closed, role labels, response and recording notices', async () => {
    install(sent);
    const { container } = render(Retrieval);
    await openDetail(container);
    await fireEvent.click(await screen.findByRole('button', { name: 'Final text' }));
    const view = container.querySelector('.request')!;
    expect(Array.from(view.querySelectorAll('pre'), (p) => p.textContent)).toEqual([
      ...sent.sections.map((s) => s.text), 'First line\nSecond line [base64 1024 bytes]', 'tool definitions',
      '[REDACTED] reply [truncated 300 chars]',
    ]);
    expect(view.querySelector('pre.memory')?.textContent).toContain(note);
    expect(view.querySelector('details')?.open).toBe(false);
    expect(view.textContent).toContain('user');
    for (const notice of ['Attachment replaced.', 'Sensitive text redacted.', 'Cut at the storage limit.']) {
      expect(view.textContent).toContain(notice);
    }
  });

  it('shows only the printed output on script retrievals until Final text is selected', async () => {
    install({ ...sent, result: 'Printed fruit count' }, { ...DETAIL, path: 'script' });
    const { container } = render(Retrieval);
    await openDetail(container);
    expect(await screen.findByText('The model saw only what the script printed.')).toBeTruthy();
    expect(container.querySelector('.sent pre')?.textContent).toBe('Printed fruit count');
    await fireEvent.click(screen.getByText('Final text'));
    expect(container.querySelector('.request')?.textContent).toContain('A helper');
  });

  it.each([
    ['off', 'Model call text recording is off.'],
    ['expired', 'This request is older than the text retention period.'],
    ['private_mail', 'No text was stored. This conversation read private mail, and such requests are not stored.'],
    ['not_recorded', 'Prompt text was not recorded for this call.'],
    ['not_found', 'No matching model call was found for this retrieval.'],
  ])('explains %s without hiding the retrieval', async (reason, sentence) => {
    install({ reason });
    const { container } = render(Retrieval);
    await openDetail(container);
    expect(await screen.findByText(sentence)).toBeTruthy();
  });
});

describe('Added memory lines', () => {
  const names = ['Door', 'Window', 'Leaves', 'Rent increased'];
  const memory = '## Relevant Facts\n' + names.map((s) => '- ' + s + ' [confidence: 0.80]').join('\n');
  const additions = {
    ...sent,
    sections: [{ ...sent.sections[1], text: memory }],
    search: [{ mode: 'on', fact_id: 'a', note: names[0] }],
    dreams: [{ mode: 'on', fact_id: 'b', note: names[1], situation: 'Synthetic' }],
    forgotten: [{ mode: 'on', fact_id: 'c', note: names[2] }],
    later_news: [{ mode: 'on', dependent_id: 'a', old: 'Door', news_id: 'd', news: names[3], present: false }],
    blocks: { messages: [JSON.stringify({ role: 'user', content: memory })] },
  };

  it('jumps to the added line in the active view and copies only recorded text', async () => {
    const writeText = vi.fn().mockResolvedValue(undefined);
    const original = Object.getOwnPropertyDescriptor(navigator, 'clipboard');
    Object.defineProperty(navigator, 'clipboard', { value: { writeText }, configurable: true });
    try {
      install(additions);
      const { container } = render(Retrieval);
      await fireEvent.click(await screen.findByRole('button', { name: /reached the model/ }));
      await screen.findByText('Later news');
      for (const view of ['Memory only', 'Final text']) {
        await fireEvent.click(screen.getByRole('button', { name: view }));
        const badges = container.querySelectorAll('.sent mark .badge');
        expect(Array.from(badges, (b) => b.textContent)).toEqual([
          'through search', 'through a dream', 'forgotten note', 'later news',
        ]);
        for (const name of names) {
          await fireEvent.click(screen.getAllByRole('button', { name })[0]);
          await waitFor(() => expect(document.activeElement?.tagName).toBe('MARK'));
          expect(document.activeElement?.textContent).toContain('- ' + name);
          expect(screen.getByRole('button', { name: view }).getAttribute('aria-pressed')).toBe('true');
        }
        await fireEvent.click(screen.getByRole('button', { name: 'Copy' }));
        expect(writeText).toHaveBeenLastCalledWith(view === 'Memory only' ? memory : memory + '\n\nuser\n' + memory);
      }
      expect(container.querySelector('.request pre:not(.memory) mark')).toBeNull();
    } finally {
      if (original) Object.defineProperty(navigator, 'clipboard', original);
      else Reflect.deleteProperty(navigator, 'clipboard');
    }
  });

  it('does not guess missing, repeated or redacted locations and leaves comparisons plain', async () => {
    const text = '- Door\n- Door\n- Window\n- [REDACTED]';
    install({ ...additions, sections: [{ ...sent.sections[1], text }],
      dreams: [{ mode: 'shadow', fact_id: 'b', note: 'Window', situation: 'Synthetic' }],
      forgotten: [{ mode: 'on', fact_id: 'c', note: '[REDACTED]' }],
      later_news: [{ ...additions.later_news[0], mode: 'shadow' }],
    });
    const { container } = render(Retrieval);
    await fireEvent.click(await screen.findByRole('button', { name: /reached the model/ }));
    await screen.findByText('would be added');
    expect(container.querySelector('.sent .note-link')).toBeNull();
    expect(container.querySelector('.sent mark')).toBeNull();
  });

  it('jumps inside only the matched recall result, including its JSON in Final text', async () => {
    const result = '1. Door\n\n=== Later news ===\n- Rent increased [confidence: 0.80]';
    const raw = JSON.stringify({ role: 'user', content: [{ type: 'tool_result', content: result }] });
    install({ ...sent, result, later_news: additions.later_news, blocks: { messages: [raw, raw] } },
      { ...DETAIL, path: 'pipeline' });
    const { container } = render(Retrieval);
    await fireEvent.click(await screen.findByRole('button', { name: /reached the model/ }));
    await screen.findByText('Later news');
    for (const view of ['Memory only', 'Final text']) {
      await fireEvent.click(screen.getByRole('button', { name: view }));
      await fireEvent.click(screen.getByRole('button', { name: 'Rent increased' }));
      expect(container.querySelectorAll('.sent mark')).toHaveLength(1);
      expect(document.activeElement?.textContent).toContain('Rent increased');
    }
    const pres = container.querySelectorAll('.request pre');
    expect(pres[pres.length - 1].querySelector('mark')).toBe(document.activeElement);
  });
});
