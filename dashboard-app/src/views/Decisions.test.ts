import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { render, screen, waitFor, cleanup } from '@testing-library/svelte';
import { readFileSync } from 'node:fs';
import { join } from 'node:path';
import Decisions from './Decisions.svelte';
import { chartPalette } from '../lib/overviewCharts';
import { ROOT_SEL, block, parseBlocks, styleBlocks } from '../lib/testing/css';

// Redesign PR 4: Decision Intelligence on paper. Every chart colour is a token that Chart.svelte resolves against the
// element the canvas sits in (with no stylesheet, jsdom, the :root values through TOKEN_FALLBACK).

const PAPER = block(parseBlocks(readFileSync(join(__dirname, '..', 'app.css'), 'utf-8')), ROOT_SEL, 50);
const OLD = ['#34d399', '#fbbf24', '#f87171', '#a78bfa']; // the old palette itself (the violet accent, the dark greys) is guarded in every file by oldPalette.test.ts

const DATA = {
  calibration_curve: [
    { bucket: '0.5', actual_success_rate: 0.4, total: 10, successes: 4, avg_confidence: 0.52 },
    { bucket: '0.8', actual_success_rate: 0.75, total: 20, successes: 15, avg_confidence: 0.81 },
  ],
  confidence_histogram: [{ range: '0.5-0.6', count: 10 }, { range: '0.8-0.9', count: 20 }],
  outcome_by_category: { architecture: { success: 5, partial: 1, failure: 2, pending: 3 }, process: { success: 2 } },
  outcome_by_stakes: { low: { success: 4, pending: 1 }, high: { failure: 1, partial: 2 } },
  reason_type_stats: { pattern: { count: 7, success_rate: 0.8, successes: 4, reviewed: 5 }, analysis: { count: 3, success_rate: 1, successes: 2, reviewed: 2 } },
  brier_history: [{ date: '2026-11-01', brier_score: 0.2 }, { date: '2026-11-02', brier_score: 0.12 }],
  daily_decisions: [{ date: '2026-11-01', count: 6, successes: 3, reviewed: 4 }, { date: '2026-11-02', count: 4, successes: 2, reviewed: 2 }],
};

type Cfg = { type: string; data: { labels: string[]; datasets: Record<string, any>[] }; options: Record<string, any> };
let configs: Cfg[] = [];
let updates: { data: Cfg['data'] }[] = [];
let body: unknown = DATA;
let status = 200;

function install() {
  configs = [];
  updates = [];
  vi.stubGlobal('fetch', vi.fn(async (url: string) => {
    if (!url.startsWith('/dashboard/calibration')) throw new Error(`unexpected ${url}`);
    return { ok: status < 400, status, json: async () => body } as Response;
  }));
  vi.stubGlobal('Chart', class {
    data: Cfg['data']; options = {};
    constructor(_el: unknown, cfg: Cfg) { configs.push(cfg); this.data = cfg.data; }
    destroy() {}
    update() { updates.push({ data: this.data }); }
  });
}
/** A paper <main> with the paper tokens set on it (jsdom has no stylesheet). */
function paperMain(withTokens = true): HTMLElement {
  const main = document.createElement('main');
  main.classList.add('page-ground');
  if (withTokens) setPaperTokens(main);
  document.body.appendChild(main);
  return main;
}
function setPaperTokens(el: HTMLElement) {
  for (const [k, v] of Object.entries(PAPER)) if (k.startsWith('--')) el.style.setProperty(k, v);
}
/** Every colour string in a chart config (datasets and options), for "no old literal" checks. */
function colours(cfg: { data: Cfg['data']; options?: Record<string, any> }): string[] {
  const out: string[] = [];
  const walk = (v: unknown, key = '') => {
    if (typeof v === 'string' && /color/i.test(key)) out.push(v);
    else if (Array.isArray(v)) v.forEach((x) => walk(x, key));
    else if (v && typeof v === 'object') for (const [k, x] of Object.entries(v)) walk(x, k);
  };
  walk(cfg.data);
  walk(cfg.options);
  return out;
}
const rgb = (c: string) => {
  const h = /^#([0-9a-f]{6})$/i.exec(c);
  if (h) return [1, 3, 5].map((i) => parseInt(c.slice(i, i + 2), 16)).join(',');
  const m = /^rgba?\(([^)]+)\)$/.exec(c);
  return m ? m[1].split(',').slice(0, 3).map((x) => x.trim()).join(',') : c;
};
const alpha = (c: string) => Number(/^rgba\([^)]*,\s*([\d.]+)\)$/.exec(c)?.[1] ?? 1);

beforeEach(() => { body = DATA; status = 200; install(); });
afterEach(() => { cleanup(); vi.unstubAllGlobals(); document.body.innerHTML = ''; });

describe('Decisions: the view', () => {
  it('shows the title, the four stats and the latest Brier score with its word', async () => {
    render(Decisions);
    expect(await screen.findByRole('heading', { level: 1, name: 'Decisions' })).toBeTruthy();
    await screen.findByText('Decisions (30d)');
    const valueOf = (label: string) => screen.getByText(label).previousElementSibling?.textContent?.trim();
    expect(valueOf('Decisions (30d)')).toBe('10');
    expect(valueOf('Reviewed (30d)')).toBe('6');
    expect(valueOf('Accuracy (30d)')).toBe('83.3%');
    expect(valueOf('Brier score')).toBe('0.120');
    // Status is never colour alone: the dot comes with a word.
    const card = screen.getByText('Latest Brier score (lower is better)').closest('.stat-card')!;
    expect(card.querySelector('.indicator')?.classList.contains('good')).toBe(true);
    expect(card.textContent).toContain('0.1200');
    expect(card.querySelector('.indicator-word')?.textContent).toBe('good');
  });

  it.each([
    [0.12, 'good', 'good'], [0.2, 'warn', 'fair'], [0.3, 'bad', 'poor'],
  ])('a Brier score of %s is %s, said as "%s"', async (score, cls, word) => {
    body = { ...DATA, brier_history: [{ date: '2026-11-02', brier_score: score }] };
    render(Decisions);
    await screen.findByText('Latest Brier score (lower is better)');
    expect(document.querySelector('.indicator')?.classList.contains(cls)).toBe(true);
    expect(document.querySelector('.indicator-word')?.textContent).toBe(word);
  });

  it('shows model scores and keeps small groups unscored', async () => {
    body = { ...DATA, model_stats: {
      'Example model': { count: 20, accuracy: 0.85, brier_score: 0.128 },
      'Not recorded': { count: 19, accuracy: null, brier_score: null },
    } };
    render(Decisions);
    const table = await screen.findByRole('table', { name: 'Calibration by model' });
    const rows = table.querySelectorAll<HTMLTableRowElement>('tbody tr');
    expect(Array.from(rows[0].cells, c => c.textContent)).toEqual(['Example model', '20', '85.0%', '0.128']);
    expect(Array.from(rows[1].cells, c => c.textContent)).toEqual(['Not recorded', '19', 'Too few to judge']);
  });

  it('with no Brier history the indicator is neutral and says nothing', async () => {
    body = { ...DATA, brier_history: [] };
    render(Decisions);
    await screen.findByText('Latest Brier score (lower is better)');
    expect(document.querySelector('.indicator')?.classList.contains('neutral')).toBe(true);
    expect(document.querySelector('.indicator-word')).toBeNull();
  });

  it('keeps its empty texts and its error text', async () => {
    body = { ...DATA, calibration_curve: [] };
    render(Decisions);
    expect(await screen.findByText('Not enough data for calibration curve')).toBeTruthy();
    cleanup();
    status = 400;
    render(Decisions);
    expect(await screen.findByText(/Failed to load decision intelligence data/)).toBeTruthy();
    expect(screen.getByRole('button', { name: 'retry' })).toBeTruthy();
  });

  it('Refresh is the shared outline pill button', async () => {
    render(Decisions);
    const btn = await screen.findByRole('button', { name: 'Refresh' });
    expect(btn.getAttribute('data-slot')).toBe('button');
  });

  it('source contract: no raw-HTML directive', () => {
    expect(readFileSync(join(__dirname, 'Decisions.svelte'), 'utf-8')).not.toContain('{@html');
  });
});

describe('Decisions: chart colours are tokens', () => {
  it('with no stylesheet every chart takes the :root values: series 0 lines and bars, the outcome palette, series 3 daily bars', async () => {
    render(Decisions);
    await waitFor(() => expect(configs).toHaveLength(7));
    const [curve, hist, cat, stakes, reason, brier, daily] = configs;
    const s0 = PAPER['--series-0'];
    expect(curve.data.datasets[0].borderColor).toBe(s0);
    expect(curve.data.datasets[0].pointBackgroundColor).toBe(s0);
    expect(rgb(curve.data.datasets[0].backgroundColor)).toBe(rgb(s0));
    expect(alpha(curve.data.datasets[0].backgroundColor)).toBe(0.1);
    // D3: the perfect-calibration line is --muted at 40%.
    expect(rgb(curve.data.datasets[1].borderColor)).toBe(rgb(PAPER['--muted']));
    expect(alpha(curve.data.datasets[1].borderColor)).toBe(0.4);
    expect(curve.data.datasets[1].borderDash).toEqual([5, 5]);
    for (const c of [hist, reason]) {
      expect(c.data.datasets[0].borderColor).toBe(s0);
      expect(rgb(c.data.datasets[0].backgroundColor)).toBe(rgb(s0));
      expect(alpha(c.data.datasets[0].backgroundColor)).toBe(0.5);
    }
    for (const c of [cat, stakes]) {
      expect(c.data.datasets.map((d) => d.label)).toEqual(['Success', 'Partial', 'Failure', 'Pending']);
      expect(c.data.datasets.map((d) => d.backgroundColor)).toEqual(['--oc-success', '--yellow', '--err-text', '--series-7'].map((t) => PAPER[t]));
    }
    expect(brier.data.datasets[0].borderColor).toBe(s0);
    expect(brier.data.datasets[0].pointBackgroundColor).toBe(s0);
    expect(alpha(brier.data.datasets[0].backgroundColor)).toBe(0.1);
    // Finish review fix 8: a single series is the neutral --series-0, rounded with no outline (it was --series-3).
    expect(daily.data.datasets[0].borderWidth).toBe(0);
    expect(rgb(daily.data.datasets[0].backgroundColor)).toBe(rgb(PAPER['--series-0']));
    expect(alpha(daily.data.datasets[0].backgroundColor)).toBe(0.5);
  });

  it("source contract: the outcome tokens are the Overview's (one hue, one meaning)", async () => {
    render(Decisions);
    await waitFor(() => expect(configs).toHaveLength(7));
    const tokenOf = chartPalette((name) => name).outcome; // the Overview's token per outcome
    const src = readFileSync(join(__dirname, 'Decisions.svelte'), 'utf-8');
    for (const o of ['success', 'partial', 'failure', 'pending']) expect(src).toContain(`${o}: 'var(${tokenOf(o)})'`);
  });

  it('paper: no old literal is left, and each colour is the paper value of its token', async () => {
    render(Decisions, { target: paperMain() });
    await waitFor(() => expect(configs).toHaveLength(7));
    for (const cfg of configs) {
      for (const c of colours(cfg)) expect(OLD.map((o) => rgb(o)), c).not.toContain(rgb(c));
    }
    const [curve, hist, cat] = configs;
    expect(curve.data.datasets[0].borderColor).toBe(PAPER['--series-0']); // not the accent: on paper that is the question frame's blue
    expect(rgb(curve.data.datasets[1].borderColor)).toBe(rgb(PAPER['--muted']));
    expect(hist.data.datasets[0].borderColor).toBe(PAPER['--series-0']);
    expect(cat.data.datasets.map((d) => d.backgroundColor)).toEqual(['--oc-success', '--yellow', '--err-text', '--series-7'].map((t) => PAPER[t]));
    expect(rgb(configs[6].data.datasets[0].backgroundColor)).toBe(rgb(PAPER['--series-0'])); // the neutral single series
    expect(curve.options.scales.x.ticks.color).toBe(PAPER['--chart-text']);
  });

});

describe('Decisions: the paper look\'s structure (source contracts)', () => {
  const css = styleBlocks(readFileSync(join(__dirname, 'Decisions.svelte'), 'utf-8'));
  const rules = parseBlocks(css);

  it('cards read the card tokens; the chart cards the large radius, the Brier card the small one', () => {
    expect(rules.get('.chart-card')).toMatchObject({ border: 'var(--card-border)', 'border-radius': 'var(--card-radius)', 'box-shadow': 'var(--card-shadow)' });
    expect(rules.get('.stat-card')).toMatchObject({ border: 'var(--card-border)', 'border-radius': 'var(--card-radius-sm)', 'box-shadow': 'var(--card-shadow)' });
    expect(rules.get('.stat-label')).toMatchObject({ 'text-transform': 'none', 'letter-spacing': '0' });
  });

  it('the title takes the paper size, and chart cells may shrink at phone width', () => {
    expect(rules.get('h1')).toMatchObject({ 'font-size': '30px', 'font-weight': '650' });
    expect(rules.get('.chart-row > *')).toMatchObject({ 'min-width': '0' });
    expect(rules.get('.view-head')).toMatchObject({ 'flex-wrap': 'wrap' });
  });
});
