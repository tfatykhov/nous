<script lang="ts">
  import { formatTick, isFiniteNumber, seriesVar, yDomain } from '../chart';
  import { axis, measureWidth, sentence, type Plot } from '../chartData';

  let { chart, horizontal = false, color = seriesVar(0), emptyText = '', chat = false }: {
    chart: Plot; horizontal?: boolean; color?: string; emptyText?: string; chat?: boolean;
  } = $props();
  let width = $state(320);
  const points = $derived(chart.series[0].values.map((v, i) => ({ cat: chart.labels[i], v })));
  const bars = $derived(chat ? points : points.filter((bar) => isFiniteNumber(bar.v)));
  // Reserve the axis and gaps before giving each column at least 56px.
  const rows = $derived(chat ? width < 56 + bars.length * 56 + (bars.length - 1) * 8 : horizontal);
  const scale = $derived(chat ? axis(chart) : null);
  // Keep the cards' magnitude tracks and hatching. In chat both signs share a zero line.
  const domain = $derived(scale?.domain ?? yDomain(chart.series[0].values.filter(isFiniteNumber), true));
  const zero = $derived(position(0));
  function position(v: number): number {
    return 100 * ((v - domain.min) / (domain.max - domain.min || 1));
  }
  const maxAbs = $derived(Math.max(Math.abs(domain.min), Math.abs(domain.max)) || 1);
  function frac(v: number): number {
    return Math.max(0, Math.min(100, (Math.abs(v) / maxAbs) * 100));
  }
</script>

<div class="bars" style:--tone={color} use:measureWidth={(w) => width = w}>
  {#if !chat && chart.title}<div class="label">{chart.title}</div>{/if}
  {#if !bars.length}
    <div class="state">{emptyText}</div>
  {:else}
    <div role="img" aria-label={sentence(chart)}>
      {#if chart.unit}<div class="unit">{chart.unit}</div>{/if}
      {#if rows}
        <div class="hlist" class:chat>
          {#each bars as bar, i (i)}
            <div class="hrow">
              <span class="cat" title={bar.cat}>{bar.cat}</span>
              <span class="track">
                {#if bar.v !== null}
                  <i class:neg={bar.v < 0} style:width="{frac(bar.v)}%"></i>
                {/if}
              </span>
              <span class="val">{bar.v === null ? '–' : chat ? bar.v : formatTick(bar.v)}</span>
            </div>
          {/each}
        </div>
      {:else}
        <div class="vwrap" class:chat>
          {#if scale}
            <div class="axis">
              {#each scale.ticks as t}
                <span style:bottom="{position(t)}%"><b>{formatTick(t)}</b></span>
              {/each}
            </div>
          {/if}
          {#each bars as bar}
            <div class="vcol">
              <span class="val">{bar.v === null ? '–' : chat ? bar.v : formatTick(bar.v)}</span>
              <span class="vtrack">
                {#if bar.v !== null}
                  <i class:neg={bar.v < 0} style:height="{chat ? Math.abs(position(bar.v) - zero) : frac(bar.v)}%"
                    style:bottom={chat ? Math.min(zero, position(bar.v)) + '%' : undefined}></i>
                {/if}
              </span>
              <span class="cat" title={bar.cat}>{bar.cat}</span>
            </div>
          {/each}
        </div>
      {/if}
    </div>
  {/if}
</div>

<style>
  .unit { font-size: 12px; color: var(--chart-axis); }
  .chat {
    position: relative;
    isolation: isolate;
    --plot-height: 160px;
  }
  @media (max-width: 480px) {
    .chat { --plot-height: 120px; }
  }
  .chat .hrow { min-height: 24px; }
  .chat .hrow .val { font-size: 12px; max-width: 38%; overflow-wrap: anywhere; }
  .chat .vcol { min-width: 0; }
  .chat .vcol .val { min-width: 0; max-width: 100%; text-align: center; }
  .chat .vtrack, .axis { height: var(--plot-height); }
  .chat .vtrack { position: relative; background: none; }
  .chat .vtrack i { position: absolute; }
  .chat.vwrap { gap: 8px; padding-left: 56px; }
  .axis {
    position: absolute;
    bottom: calc(0.25rem + 16px);
    left: 56px;
    right: 0;
    z-index: -1;
    color: var(--chart-axis);
    font-size: 12px;
  }
  .axis span {
    position: absolute;
    width: 100%;
    border-bottom: 1px solid var(--chart-grid);
    text-align: right;
    line-height: 0;
  }
  .axis b {
    position: absolute;
    right: calc(100% + 0.45rem);
    white-space: nowrap;
    font-weight: normal;
  }
  .chat .cat { line-height: 16px; }
  .bars {
    min-width: 0;
    overflow-x: auto;
  }
  .label {
    color: var(--muted);
    font-size: 0.78rem;
    margin-bottom: 0.4rem;
  }
  .state {
    color: var(--muted);
    font-size: 0.78rem;
  }
  .hlist {
    display: flex;
    flex-direction: column;
    gap: 0.35rem;
  }
  .hrow {
    display: flex;
    align-items: center;
    gap: 0.5rem;
    font-size: 0.8rem;
  }
  .cat {
    font-size: 12px;
    color: var(--muted);
    white-space: nowrap;
    overflow: hidden;
    text-overflow: ellipsis;
    max-width: 40%;
    flex: none;
    width: 40%;
  }
  .track {
    flex: 1;
    height: 8px;
    background: var(--chart-grid);
    border-radius: 4px;
    overflow: hidden;
  }
  .track i,
  .vtrack i {
    display: block;
    background: var(--tone);
    border-radius: 4px;
  }
  /* A negative bar is as long as its magnitude; the diagonal hatch + the
     signed value label carry the sign so it is never mistaken for positive. */
  .track i.neg,
  .vtrack i.neg {
    background-image: repeating-linear-gradient(
      45deg,
      var(--scrim) 0,
      var(--scrim) 2px,
      transparent 2px,
      transparent 5px
    );
  }
  .track i {
    height: 100%;
  }
  .val {
    color: var(--text);
    font-variant-numeric: tabular-nums;
    font-size: 0.78rem;
    min-width: 2.5rem;
    text-align: right;
  }
  .vwrap {
    display: flex;
    gap: 0.5rem;
    align-items: flex-end;
    min-height: 120px;
  }
  .vcol {
    display: flex;
    flex-direction: column;
    align-items: center;
    gap: 0.25rem;
    flex: 1;
    min-width: 32px;
  }
  .vtrack {
    width: 60%;
    height: 96px;
    background: var(--chart-grid);
    border-radius: 4px;
    display: flex;
    align-items: flex-end;
    overflow: hidden;
  }
  .vtrack i {
    width: 100%;
  }
  .vcol .cat {
    width: auto;
    max-width: 100%;
    font-size: 12px;
  }
</style>
