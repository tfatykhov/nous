<script lang="ts">
  import { formatTick, isFiniteNumber, lineSegments, seriesVar } from '../chart';
  import { axis, day, reading, sentence, type Plot } from '../chartData';

  let { chart, strokes, yLabel = '', xLabel = '', emptyText = '', chat = false }: {
    chart: Plot; strokes?: string[]; yLabel?: string; xLabel?: string; emptyText?: string; chat?: boolean;
  } = $props();

  let width = $state(320);
  let cursor = $state<number | null>(null);
  const w = $derived(width || 320);
  const left = 42;
  const hasUnit = $derived(yLabel === chart.unit || yLabel.endsWith(' (' + chart.unit + ')') || yLabel.endsWith(' ' + chart.unit));
  const title = $derived(yLabel && chart.unit && !hasUnit
    ? yLabel + ' (' + chart.unit + ')' : yLabel || chart.unit);
  const top = $derived(title ? 30 : 10);
  const plotHeight = $derived(chat ? (w < 400 ? 120 : 160) : Math.max(100, w / 2 - top - 22));
  const right = $derived(w - 8);
  const bottom = $derived(top + plotHeight);
  const last = $derived(chart.labels.length - 1);
  const ticks = $derived(last > 1 ? [0, Math.floor(last / 2), last] : [0, last]);
  function caption(i: number) {
    const text = day(chart.labels[i]);
    const room = Math.max(3, Math.floor((right - left) / (ticks.length === 3 ? 25 : 16)));
    return text.length > room ? text.slice(0, room - 1) + '…' : text;
  }
  const scale = $derived(axis(chart));
  const summary = $derived(sentence(chart));
  const selected = $derived(cursor === null ? last : Math.min(cursor, last));
  const readout = $derived(day(chart.labels[selected] ?? '') + ': ' + chart.series.map((s) =>
    (chart.series.length > 1 ? s.name + ' ' : '') + reading(s.values[selected], chart.unit)).join(', '));

  // Match SVG coordinates to CSS pixels so the axis stays at 12px even inside a narrow card.
  function measure(node: HTMLElement) {
    if (typeof ResizeObserver !== 'function') return;
    const observer = new ResizeObserver(() => width = node.clientWidth);
    observer.observe(node);
    return { destroy: () => observer.disconnect() };
  }

  function x(i: number) {
    return left + (right - left) * (last > 0 ? i / last : 0.5);
  }
  function y(v: number) {
    const domain = scale!.domain;
    return bottom - plotHeight * ((v - domain.min) / (domain.max - domain.min));
  }
  const lines = $derived(chart.series.map((s, i) => ({
    label: s.name,
    stroke: strokes?.[i] ?? seriesVar(i),
    dash: chat ? [undefined, '7 4', '2 4', '8 4 2 4'][i] : undefined,
    segments: scale ? lineSegments(s.values.flatMap((v, i) => isFiniteNumber(v) ? [{i, v}] : []), x, y) : [],
  })));

  function pick(event: PointerEvent) {
    if (event.type === 'pointermove' && !event.buttons) return;
    const plot = event.currentTarget as HTMLElement;
    if (event.type === 'pointerdown') plot.setPointerCapture(event.pointerId);
    const fraction = (event.clientX - plot.getBoundingClientRect().left - left) / (right - left);
    cursor = Math.round(Math.max(0, Math.min(1, fraction)) * last);
  }
  function move(event: KeyboardEvent) {
    if (event.key === 'ArrowLeft') cursor = Math.max(0, selected - 1);
    else if (event.key === 'ArrowRight') cursor = Math.min(last, selected + 1);
    else if (event.key === 'Home') cursor = 0;
    else if (event.key === 'End') cursor = last;
    else return;
    event.preventDefault();
  }
</script>

{#snippet drawing()}
  {#if scale}
    <svg viewBox="0 0 {w} {bottom + 24}" role="img" aria-hidden={chat} aria-label={summary}>
      {#each scale.ticks as t}
        <line x1={left} y1={y(t)} x2={right} y2={y(t)} stroke="var(--chart-grid)" stroke-width="1" />
        <text x={left - 6} y={y(t) + 4} text-anchor="end">{formatTick(t)}</text>
      {/each}
      {#if scale.domain.zeroBreak}
        <text x={left - 6} y={bottom + 16} text-anchor="end">~</text>
      {/if}
      {#each lines as line}
        {#each line.segments as segment}
          {#if segment.includes(' ')}
            <polyline class="ln" points={segment} fill="none" stroke={line.stroke} stroke-dasharray={line.dash} />
          {:else}
            {@const xy = segment.split(',')}
            <circle cx={xy[0]} cy={xy[1]} r="2.5" fill={line.stroke} />
          {/if}
        {/each}
      {/each}
      {#if title}<text x="0" y="12">{title}</text>{/if}
      {#if chat}
        {#each ticks as i}
          <text x={x(i)} y={bottom + 19} text-anchor={i === 0 ? 'start' : i === last ? 'end' : 'middle'}>
            {caption(i)}
          </text>
        {/each}
        {#if cursor !== null}
          <line x1={x(selected)} x2={x(selected)} y1={top} y2={bottom} stroke="var(--muted)" />
          {#each chart.series as s, i}
            {@const v = s.values[selected]}
            {#if v !== null}
              <circle cx={x(selected)} cy={y(v)} r="4" fill={lines[i].stroke} stroke="var(--surface)" />
            {/if}
          {/each}
        {/if}
      {:else if xLabel}
        <text x={right} y={bottom + 19} text-anchor="end">{xLabel}</text>
      {/if}
    </svg>
  {/if}
{/snippet}

<div class="line" use:measure>
  {#if !chat && chart.title}<div class="label">{chart.title}</div>{/if}
  {#if !scale}
    <div class="state">{emptyText}</div>
  {:else}
    {#if chat}
      <div class="interactive" role="slider" tabindex="0" aria-label={summary}
        aria-valuemin="0" aria-valuemax={last} aria-valuenow={selected} aria-valuetext={readout}
        onkeydown={move} onpointerdown={pick} onpointermove={pick}>
        {@render drawing()}
      </div>
    {:else}
      {@render drawing()}
    {/if}
    {#if !chat || lines.length > 1}
      <div class="legend">
        {#each lines as line}
          <span class="lg">
            {#if chat}
              <svg aria-hidden="true" width="32" height="8">
                <line x1="0" x2="32" y1="4" y2="4" stroke={line.stroke} stroke-width="2" stroke-dasharray={line.dash} />
              </svg>
            {:else}
              <i style:background={line.stroke}></i>
            {/if}
            {line.label}
          </span>
        {/each}
      </div>
    {/if}
    {#if chat && cursor !== null}<div class="readout">{readout}</div>{/if}
  {/if}
</div>

<style>
  .line { min-width: 0; }
  .label, .state { color: var(--muted); font-size: 0.78rem; }
  .label { margin-bottom: 0.3rem; }
  .interactive { touch-action: pan-y; user-select: none; cursor: crosshair; }
  .interactive:focus-visible { outline: var(--field-focus); }
  .readout { margin-top: 0.5rem; font-weight: 600; font-variant-numeric: tabular-nums; }
  svg { display: block; }
  .line > svg, .interactive svg { width: 100%; height: auto; }
  .ln {
    stroke-width: var(--line-width);
    stroke-linecap: var(--line-cap);
    stroke-linejoin: var(--line-join);
  }
  text {
    fill: var(--chart-axis);
    font-size: 12px;
  }
  .legend {
    display: flex;
    gap: 0.8rem;
    flex-wrap: wrap;
    margin-top: 0.3rem;
  }
  .lg {
    display: inline-flex;
    align-items: center;
    gap: 0.3rem;
    color: var(--muted);
    font-size: 0.75rem;
  }
  .lg i { width: 9px; height: 3px; border-radius: 2px; }
</style>
