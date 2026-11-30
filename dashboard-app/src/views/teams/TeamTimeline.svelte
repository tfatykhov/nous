<script lang="ts">
  import { untrack } from 'svelte';
  import { fmtClockUtc, fmtUtc } from '../../lib/harness';
  import {
    barsOf, factsOf, rowNames, rowOf, spanOf, ticksOf, type Bar, type TeamAnswer, type TeamMessage,
  } from '../../lib/teams';

  // How the team is working: a row for the owner, the coordinator and each member; a bar is a task being worked on, a
  // short mark a decision of the coordinator, a line a message, from its plain end to its dot. The slider replays the
  // log: what comes later is dimmed. A line or a dot selects its message in the log, where the same choice can be made
  // with the keyboard; the picture itself is one image to a screen reader.
  let {
    answer,
    now,
    step = $bindable(null),
    selected = $bindable(null),
  }: {
    answer: TeamAnswer;
    now: number;
    /** How many of the lines are shown; null: all, the ones still to come too. */
    step?: number | null;
    selected?: number | null;
  } = $props();

  const ROW = 38, TOP = 12, AXIS = 26, HALF = 11, MIN_WIDTH = 560, EDGE = 10;

  let width = $state(0);
  let w = $derived(Math.max(MIN_WIDTH, width));
  // While a session is open the picture moves on every ten seconds, not every second.
  let clock = $derived(Math.floor(now / 10_000) * 10_000);
  let span = $derived(spanOf(answer, clock));
  let rows = $derived(rowNames(answer.tasks, answer.messages));
  let lines = $derived(answer.messages);
  let shown = $derived(step === null ? lines.length : Math.min(step, lines.length));
  let cut = $derived(shown < lines.length ? Date.parse(lines[shown - 1].at) : Infinity);
  let bars = $derived(span ? barsOf(answer, span) : []);
  let ticks = $derived(span ? ticksOf(span, Math.max(3, Math.floor(w / 90))) : []);
  let long = $derived(span !== null && span.to - span.from > 20 * 3_600_000);
  let height = $derived(TOP + rows.length * ROW + AXIS);

  const x = (at: number) => (span ? EDGE + ((at - span.from) / (span.to - span.from)) * (w - 2 * EDGE) : 0);
  const y = (row: number) => TOP + row * ROW + ROW / 2;
  const barWidth = (bar: Bar) => Math.max(6, x(bar.to) - x(bar.from));
  /** What of a bar's label fits in it; the number of a task alone, else nothing. */
  function fits(bar: Bar): string {
    const room = barWidth(bar) - 11;
    if (bar.label.length * 6.1 <= room) return bar.label;
    const number = bar.label.split(' ')[0];
    if (bar.task === null || number.length * 7 > room) return '';
    const chars = Math.floor(room / 6.1);
    return chars > number.length + 4 ? `${bar.label.slice(0, chars - 1).trimEnd()}…` : number;
  }
  type Drawn = { m: TeamMessage; i: number; from: number; to: number };
  let drawn = $derived.by((): Drawn[] =>
    lines.flatMap((m, i) => {
      const a = rowOf(rows, m.sender);
      const b = rowOf(rows, m.recipient);
      if (a < 0 || b < 0 || a === b) return [];
      const down = b > a ? 1 : -1;
      return [{ m, i, from: y(a) + down * HALF, to: y(b) - down * HALF }];
    }));
  let summary = $derived(
    `${factsOf(answer.tasks).members.length} members, ${bars.filter((b) => b.task !== null).length} tasks begun, ${lines.length} messages.`);

  let scroll = $state<HTMLElement | null>(null);
  // The width, watched where ResizeObserver exists (jsdom has none: the picture is at its least width there).
  $effect(() => {
    if (!scroll || typeof ResizeObserver === 'undefined') return;
    const watch = new ResizeObserver((entries) => (width = Math.round(entries[0].contentRect.width)));
    watch.observe(scroll);
    return () => watch.disconnect();
  });
  // On a narrow screen an open session's picture starts with the present near its right edge.
  let brought = false;
  $effect(() => {
    if (brought || !scroll || width === 0) return;
    brought = true;
    const present = untrack(() => (span && answer.session?.ended_at === null ? x(span.now) : null));
    if (present !== null) scroll.scrollLeft = present - width + 24;
  });

  function pick(drawnLine: Drawn) {
    selected = drawnLine.m.id;
    if (step !== null && step <= drawnLine.i) step = drawnLine.i + 1;
  }
  function replay(e: Event) {
    const n = Number((e.currentTarget as HTMLInputElement).value);
    step = n >= lines.length ? null : n;
    selected = lines[n - 1]?.id ?? null;
  }
</script>

<section class="card" aria-labelledby="team-work">
  <h3 id="team-work">How the team is working</h3>
  <p class="hint">A bar is a task being worked on. A short mark is a decision of the coordinator. A line is a message, from the plain end to the dot. Times are UTC.</p>
  {#if span}
    <div class="picture">
      <div class="names" aria-hidden="true" style:padding-top="{TOP}px">
        {#each rows as name, r (r)}<span style:height="{ROW}px">{name}</span>{/each}
      </div>
      <div class="scroll" bind:this={scroll}>
        <svg viewBox="0 0 {w} {height}" width={w} {height} role="img" aria-label="How the team is working: {summary}">
          {#if span.to > span.now}
            <rect class="later" x={x(span.now)} y={TOP} width={x(span.to) - x(span.now)} height={rows.length * ROW} rx="8" />
            {#if x(span.to) - x(span.now) > 50}<text x={(x(span.now) + x(span.to)) / 2} y={TOP + 14} text-anchor="middle">not yet</text>{/if}
          {/if}
          {#each rows as name, r (r)}<line class="rule" x1={EDGE} x2={w - EDGE} y1={y(r)} y2={y(r)} />{/each}
          {#each ticks as at (at)}
            <text x={x(at)} y={TOP + rows.length * ROW + 18} text-anchor={x(at) < 24 ? 'start' : x(at) > w - 24 ? 'end' : 'middle'}>{long
              ? fmtUtc(new Date(at).toISOString()).replace(' UTC', '') : fmtClockUtc(new Date(at).toISOString()).replace(' UTC', '')}</text>
          {/each}
          {#each drawn as d (d.m.id)}
            <line class="said" class:on={d.m.id === selected} class:dim={d.i >= shown} x1={x(Date.parse(d.m.at))} x2={x(Date.parse(d.m.at))} y1={d.from} y2={d.to} />
          {/each}
          {#each answer.coordinator?.decisions ?? [] as d, i (i)}
            {@const at = x(Date.parse(d.at))}
            <rect class="bar bar--ok" class:dim={Date.parse(d.at) > cut} x={at - 9} y={y(1) - HALF} width="10" height={HALF * 2} rx="4"><title>Decided at {fmtClockUtc(d.at)}</title></rect>
          {/each}
          {#each bars as bar, i (i)}
            {@const r = rowOf(rows, bar.row)}
            {#if r >= 0}
              <g class:dim={bar.from > cut}>
                <rect class="bar bar--{bar.tone}" x={x(bar.from)} y={y(r) - HALF} width={barWidth(bar)} height={HALF * 2} rx="6"><title>{bar.says}</title></rect>
                {#if fits(bar)}<text class="label" x={x(bar.from) + 7} y={y(r) + 4}>{fits(bar)}</text>{/if}
              </g>
            {/if}
          {/each}
          {#each drawn as d (d.m.id)}
            <!-- svelte-ignore a11y_click_events_have_key_events -->
            <g class="hit" role="presentation" class:dim={d.i >= shown} onclick={() => pick(d)}>
              <line class="reach" x1={x(Date.parse(d.m.at))} x2={x(Date.parse(d.m.at))} y1={d.from} y2={d.to} />
              <circle class="dot" class:on={d.m.id === selected} cx={x(Date.parse(d.m.at))} cy={d.to} r={d.m.id === selected ? 5 : 3.6} />
              <title>{fmtClockUtc(d.m.at)}, {d.m.sender} to {d.m.recipient}</title>
            </g>
          {/each}
        </svg>
      </div>
    </div>
    <ul class="legend" aria-label="Colours">
      <li><i class="mark mark--info"></i>working</li>
      <li><i class="mark mark--ok"></i>done</li>
      <li><i class="mark mark--warn"></i>could not finish</li>
      <li><i class="mark mark--bad"></i>failed</li>
      <li><i class="mark mark--said"></i>message</li>
    </ul>
    {#if lines.length > 1}
      <div class="replay">
        <label for="team-replay">Replay</label>
        <input id="team-replay" type="range" min="1" max={lines.length} value={shown} oninput={replay}
          aria-valuetext="message {shown} of {lines.length}" />
        <output for="team-replay">{fmtClockUtc(lines[shown - 1].at)}, message {shown} of {lines.length}</output>
      </div>
    {/if}
  {/if}
</section>

<style>
  .card { background: var(--surface); border: var(--card-border); border-radius: var(--card-radius); box-shadow: var(--card-shadow);
    padding: 1.125rem 1.25rem; margin-bottom: 1rem; min-width: 0; }
  h3 { font-size: 0.9375rem; font-weight: 650; margin: 0; }
  .hint { font-size: 0.75rem; color: var(--muted); margin: 0.125rem 0 0; }
  .picture { display: grid; grid-template-columns: auto minmax(0, 1fr); gap: 0 0.75rem; margin-top: 0.75rem; }
  .names { display: flex; flex-direction: column; max-width: 9rem; font-size: 0.8125rem; font-weight: 600; }
  .names span { display: flex; align-items: center; line-height: 1.15; overflow-wrap: anywhere; overflow: hidden; }
  .scroll { overflow-x: auto; min-width: 0; }
  svg { display: block; }
  text { font-family: var(--font-ui); font-size: 12px; fill: var(--muted); }
  text.label { font-weight: 500; fill: var(--text); pointer-events: none; }
  .rule { stroke: var(--border); }
  .later { fill: var(--wash); }
  .bar { stroke-opacity: 0.45; stroke-width: 1; fill: var(--wash); stroke: var(--muted); }
  .bar--info { fill: var(--info-bg); stroke: var(--pending); }
  .bar--ok { fill: var(--ok-bg); stroke: var(--green); }
  .bar--warn { fill: var(--warn-bg); stroke: var(--yellow); }
  .bar--bad { fill: var(--err-bg); stroke: var(--red); }
  .said { stroke: var(--field-border); stroke-width: 1.4; }
  .said.on { stroke: var(--accent); stroke-width: 2.5; }
  .reach { stroke: transparent; stroke-width: 12; }
  .dot { fill: var(--text); }
  .dot.on { fill: var(--accent); }
  .hit { cursor: pointer; }
  .dim { opacity: 0.22; transition: opacity var(--transition); }
  .legend { display: flex; flex-wrap: wrap; gap: 0.25rem 0.875rem; list-style: none; margin: 0.5rem 0 0; padding: 0; font-size: 0.75rem; color: var(--muted); }
  .legend li { display: flex; align-items: center; gap: 0.375rem; }
  .mark { width: 0.5rem; height: 0.5rem; border-radius: 50%; }
  .mark--info { background: var(--pending); }
  .mark--ok { background: var(--green); }
  .mark--warn { background: var(--yellow); }
  .mark--bad { background: var(--red); }
  .mark--said { background: var(--text); }
  .replay { display: flex; align-items: center; gap: 0.875rem; flex-wrap: wrap; margin-top: 0.75rem; }
  .replay label { font-size: 0.75rem; color: var(--muted); }
  .replay input { flex: 1; min-width: 8rem; accent-color: var(--action); }
  .replay input:focus-visible { outline: 2px solid var(--focus-ring); outline-offset: 4px; border-radius: 999px; }
  .replay output { font-size: 0.8125rem; font-weight: 650; font-stretch: 82%; min-width: 11rem; }
  @media (max-width: 768px) {
    .names { max-width: 6.5rem; }
    .replay input { min-height: 2.75rem; flex-basis: 100%; }
  }
</style>
