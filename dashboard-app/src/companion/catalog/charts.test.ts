import { describe, it, expect, beforeEach, afterEach, vi } from 'vitest';
import { render, cleanup } from '@testing-library/svelte';
import SparklineView from './SparklineView.svelte';
import LineChartView from './LineChartView.svelte';
import BarChartView from './BarChartView.svelte';
import { store } from '../store.svelte';

// F094 chart adapter tests: hand-rolled SVG, renderer-owned states. Assert
// against real SVG/DOM. chart.test.ts already covers the pure geometry.

const SURFACE = 'chart-test-surface';

function seed(dataModel: Record<string, unknown>) {
  store.reset();
  store.apply(null, {
    version: 'v1.0',
    createSurface: {
      surfaceId: SURFACE,
      catalogId: 'nous-core',
      components: [],
      dataModel,
      metadata: { extensions: { com_nous_nonce: 'n' } },
    },
  } as never);
}

const series = (vs: (number | null)[], unit = 'bpm', meta: Record<string, unknown> = {}) => ({
  kind: 'series',
  unit,
  points: vs.map((v, i) => ({ t: `2026-08-${String(i + 1).padStart(2, '0')}`, v })),
  meta: { dropped: 0, downsampled_from: null, ...meta },
});

beforeEach(() => store.reset());
afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
});

describe('SparklineView', () => {
  function renderSpark(path: string, extra: Record<string, unknown> = {}) {
    return render(SparklineView, {
      props: { surfaceId: SURFACE, comp: { id: 's', component: 'Sparkline', path, ...extra } },
    });
  }

  it('draws a polyline and the current value for a normal series', () => {
    seed({ hr: series([62, 60, 58, 61]) });
    const { container } = renderSpark('/hr', { label: 'resting', tone: 'ok' });
    expect(container.querySelectorAll('polyline').length).toBeGreaterThanOrEqual(1);
    expect(container.textContent).toContain('resting');
    expect(container.textContent).toContain('61 bpm'); // last value
    // tone → token, never a literal colour
    expect((container.querySelector('.spark') as HTMLElement).style.getPropertyValue('--tone')).toBe(
      'var(--ok-mark)',
    );
  });

  it('renders the empty state (§3.1), not a blank box', () => {
    seed({ hr: series([], 'bpm', { reason: 'no rows' }) });
    const { container } = renderSpark('/hr');
    expect(container.querySelector('polyline')).toBeNull();
    expect(container.textContent).toContain('no data');
    expect(container.textContent).toContain('no rows');
  });

  it('renders a single reading as a figure, never a one-point line', () => {
    seed({ hr: series([62]) });
    const { container } = renderSpark('/hr');
    expect(container.querySelector('svg')).toBeNull();
    expect(container.textContent).toContain('single reading');
  });

  it('breaks the line at a gap and reports dropped count', () => {
    seed({ hr: series([62, null, 58, 61]) });
    const { container } = renderSpark('/hr');
    // index 0 is isolated (gap at 1) → a dot; 58-61 is a real segment → a line.
    // (F096 adds an end dot — `circle.end` — on top of the last real reading;
    // it is excluded here so the isolated-reading count stays what it means.)
    expect(container.querySelectorAll('polyline').length).toBe(1);
    expect(container.querySelectorAll('circle:not(.end)').length).toBe(1);
    expect(container.querySelectorAll('circle.end').length).toBe(1);
    expect(container.textContent).toContain('1 gap');
  });

  it('dots isolated readings separated by gaps instead of an empty chart', () => {
    // [62, gap, 58] → two one-coordinate segments; polylines stroke nothing, so
    // without the dot fallback the chart is blank (codex P2).
    seed({ hr: series([62, null, 58]) });
    const { container } = renderSpark('/hr');
    expect(container.querySelectorAll('polyline').length).toBe(0);
    expect(container.querySelectorAll('circle:not(.end)').length).toBe(2);
    // F096: the last reading is already an isolated dot — no end dot on top.
    expect(container.querySelectorAll('circle.end').length).toBe(0);
  });

  it('F096: marks the current reading with one end dot and never a fill', () => {
    seed({ hr: series([62, 60, 58, 61]) });
    const { container } = renderSpark('/hr');
    expect(container.querySelectorAll('circle.end').length).toBe(1);
    expect(container.querySelector('polygon')).toBeNull(); // not zero-based ⇒ no area
  });

  it('F096: shades the focus window from the source-declared meta.focus_from', () => {
    seed({ hr: series([62, 60, 58, 61, 59, 57], 'bpm', { focus_from: '2026-08-04' }) });
    const { container } = renderSpark('/hr');
    const rect = container.querySelector('rect.focus');
    expect(rect).not.toBeNull();
    // index 3 of 6 on a 260-wide viewBox with 6px pad: 6 + 248*3/5 = 154.8
    expect(rect?.getAttribute('x')).toBe('154.8');
    expect(rect?.getAttribute('width')).toBe('105.2');
    seed({ hr: series([62, 60, 58], 'bpm', { focus_from: '2027-01-01' }) });
    expect(renderSpark('/hr').container.querySelector('rect.focus')).toBeNull(); // no point in window
  });

  it('F096: trendline draws the rolling mean over a faint raw line, never across a gap', () => {
    seed({ hr: series([62, 60, 58, 61, 59, 57, null, 55, 54, 56]) });
    const { container } = renderSpark('/hr', { trendline: true });
    const raw = container.querySelectorAll('polyline.raw');
    const main = container.querySelectorAll('polyline:not(.raw)');
    expect(raw.length).toBe(2); // two runs either side of the gap
    expect(main.length).toBe(2); // the mean breaks at the same gap
    expect(container.querySelectorAll('circle.end').length).toBe(1);
  });

  it('F096: with a trendline the end dot marks the last RAW reading, not the last mean', () => {
    // [1, 10, 1]: the rolling mean ends at 4; the current reading is 1 — the
    // dot must sit on the raw line's last point (codex P2 on #630).
    seed({ hr: series([1, 10, 1]) });
    const { container } = renderSpark('/hr', { trendline: true });
    const dot = container.querySelector('circle.end');
    const raw = container.querySelector('polyline.raw')?.getAttribute('points') ?? '';
    const lastRaw = raw.split(' ').pop();
    expect(`${dot?.getAttribute('cx')},${dot?.getAttribute('cy')}`).toBe(lastRaw);
    const mean = container.querySelector('polyline:not(.raw)')?.getAttribute('points') ?? '';
    expect(mean.split(' ').pop()).not.toBe(lastRaw);
  });

  it('shows a break marker when the domain excludes zero', () => {
    seed({ hr: series([58, 62, 60, 61]) });
    const { container } = renderSpark('/hr');
    expect(container.querySelector('text.brk')?.textContent).toBe('~');
  });

  it('renders a defensive state when the path is not a series', () => {
    seed({ hr: [1, 2, 3] });
    const { container } = renderSpark('/hr');
    expect(container.textContent).toContain('not a series');
    expect(container.textContent).toContain('array');
  });
});

describe('BarChartView', () => {
  const cats = (pairs: [string, number][]) => ({
    kind: 'series',
    unit: '',
    points: pairs.map(([t, v]) => ({ t, v })),
    meta: {},
  });

  it('renders one bar per category, always zero-based', () => {
    seed({ ep: cats([['body_battery', 98], ['hrv', 40], ['spo2', 95]]) });
    const { container } = render(BarChartView, {
      props: {
        surfaceId: SURFACE,
        comp: { id: 'b', component: 'BarChart', path: '/ep', orientation: 'horizontal', tone: 'ok' },
      },
    });
    expect(container.querySelectorAll('.hrow').length).toBe(3);
    expect(container.textContent).toContain('body_battery');
    // a small value still yields a visible non-negative bar width (zero-based)
    const widths = [...container.querySelectorAll('.track i')].map(
      (i) => (i as HTMLElement).style.width,
    );
    expect(widths.every((w) => parseFloat(w) >= 0)).toBe(true);
  });

  it('renders vertical bars when orientation is vertical (default)', () => {
    seed({ ep: { ...cats([['a', 5], ['b', 9]]), unit: 'kg' } });
    const { container } = render(BarChartView, {
      props: { surfaceId: SURFACE, comp: { id: 'b', component: 'BarChart', path: '/ep' } },
    });
    expect(container.querySelectorAll('.vcol').length).toBe(2);
    expect(container.querySelector('.unit')?.textContent).toBe('kg');
    expect(container.querySelector('[role="img"]')?.getAttribute('aria-label')).toBe('Bar chart, a 5 kg, b 9 kg.');
  });

  it('sizes negative bars by magnitude, not by vanishing (codex P2)', () => {
    // Pre-fix (v-min)/span gave the most-negative bar 0% and reversed the rest.
    seed({ ep: cats([['a', -10], ['b', -5]]) });
    const { container } = render(BarChartView, {
      props: {
        surfaceId: SURFACE,
        comp: { id: 'b', component: 'BarChart', path: '/ep', orientation: 'horizontal' },
      },
    });
    const fills = [...container.querySelectorAll('.track i')] as HTMLElement[];
    expect(parseFloat(fills[0].style.width)).toBeCloseTo(100); // -10 → longest
    expect(parseFloat(fills[1].style.width)).toBeCloseTo(50); //  -5 → half
    // both are negative, so both carry the sign marker
    expect(fills.every((i) => i.classList.contains('neg'))).toBe(true);
  });

  it('gives equal-magnitude opposite-sign bars equal length, marks the negative', () => {
    seed({ ep: cats([['up', 10], ['down', -10]]) });
    const { container } = render(BarChartView, {
      props: {
        surfaceId: SURFACE,
        comp: { id: 'b', component: 'BarChart', path: '/ep', orientation: 'horizontal' },
      },
    });
    const fills = [...container.querySelectorAll('.track i')] as HTMLElement[];
    expect(parseFloat(fills[0].style.width)).toBeCloseTo(100);
    expect(parseFloat(fills[1].style.width)).toBeCloseTo(100);
    expect(fills[0].classList.contains('neg')).toBe(false);
    expect(fills[1].classList.contains('neg')).toBe(true);
  });
});

describe('LineChartView', () => {
  it('draws one polyline group per series with a legend', () => {
    seed({
      out: {
        kind: 'series',
        unit: 's',
        keys: ['success', 'failure'],
        points: [
          { t: '2026-08-01', success: 3, failure: 1 },
          { t: '2026-08-02', success: 5, failure: 2 },
          { t: '2026-08-03', success: 4, failure: 0 },
        ],
        meta: {},
      },
    });
    const { container } = render(LineChartView, {
      props: {
        surfaceId: SURFACE,
        comp: {
          id: 'l',
          component: 'LineChart',
          path: '/out',
          label: 'outcomes',
          yLabel: 'Times',
          series: [
            { key: 'success', label: 'ok', tone: 'ok' },
            { key: 'failure', label: 'bad', tone: 'crit' },
          ],
        },
      },
    });
    expect(container.querySelectorAll('polyline').length).toBeGreaterThanOrEqual(2);
    expect(container.querySelectorAll('.legend .lg').length).toBe(2);
    expect(container.querySelector('svg')?.textContent).toContain('Times (s)');
    expect(container.querySelector('svg')?.getAttribute('aria-label')).toContain('ok from 3 to 4 s, lowest 3, highest 5');
    expect(container.querySelector('[role="slider"]')).toBeNull();
    expect(container.textContent).toContain('ok');
    expect(container.textContent).toContain('bad');
  });

  it('caps at 4 series', () => {
    const pts = [
      { t: '2026-08-01', a: 1, b: 2, c: 3, d: 4, e: 5 },
      { t: '2026-08-02', a: 2, b: 3, c: 4, d: 5, e: 6 },
    ];
    seed({ m: { kind: 'series', unit: '', points: pts, meta: {} } });
    const { container } = render(LineChartView, {
      props: {
        surfaceId: SURFACE,
        comp: {
          id: 'l',
          component: 'LineChart',
          path: '/m',
          series: ['a', 'b', 'c', 'd', 'e'].map((k) => ({ key: k })),
        },
      },
    });
    expect(container.querySelectorAll('.legend .lg').length).toBe(4);
  });

  it('draws a dot for a single-timestamp series instead of an empty plot', () => {
    // One coordinate has no segment to stroke; without the dot fallback the
    // chart shows axes + legend but no data (codex P2).
    seed({
      out: { kind: 'series', unit: '', keys: ['success'], points: [{ t: 'd1', success: 7 }], meta: {} },
    });
    const { container } = render(LineChartView, {
      props: {
        surfaceId: SURFACE,
        comp: { id: 'l', component: 'LineChart', path: '/out', series: [{ key: 'success' }] },
      },
    });
    expect(container.querySelectorAll('polyline').length).toBe(0);
    expect(container.querySelectorAll('circle').length).toBe(1);
  });

  it('breaks the line at a gap and dots an isolated reading between gaps', () => {
    // Middle + last present, index-2 missing → a lone point at index 0 (dot)
    // and a 2-point segment at indices 2-3 (polyline), never one bridged line.
    seed({
      out: {
        kind: 'series',
        unit: '',
        keys: ['v'],
        points: [{ t: 'a', v: 5 }, { t: 'b' }, { t: 'c', v: 8 }, { t: 'd', v: 9 }],
        meta: { dropped: 1 },
      },
    });
    const { container } = render(LineChartView, {
      props: {
        surfaceId: SURFACE,
        comp: { id: 'l', component: 'LineChart', path: '/out', series: [{ key: 'v' }] },
      },
    });
    expect(container.querySelectorAll('circle').length).toBe(1); // isolated a
    expect(container.querySelectorAll('polyline').length).toBe(1); // c–d
  });

  it('survives duplicate series keys without a keyed-each crash', () => {
    // The schema and _binding_rules both accept two specs with the same key;
    // keying the each by index (not ln.key) keeps one bad chart from taking
    // down its surface (codex P2).
    seed({
      out: {
        kind: 'series',
        unit: '',
        keys: ['v'],
        points: [{ t: 'a', v: 1 }, { t: 'b', v: 2 }],
        meta: {},
      },
    });
    expect(() =>
      render(LineChartView, {
        props: {
          surfaceId: SURFACE,
          comp: {
            id: 'l',
            component: 'LineChart',
            path: '/out',
            series: [{ key: 'v' }, { key: 'v' }],
          },
        },
      }),
    ).not.toThrow();
  });
});
