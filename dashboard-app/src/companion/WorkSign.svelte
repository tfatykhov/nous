<script module lang="ts">
  export type Picture = 'nous' | 'search' | 'read' | 'run' | 'write' | 'chart';

  const PICTURES = new Map<string | undefined, Picture>([
    ['search', 'search'], ['memory', 'search'],
    ['page', 'read'], ['browser', 'read'], ['file', 'read'],
    ['command', 'run'],
    ['card', 'write'],
    ['chart', 'chart'],
  ]);

  /** The picture for the running step. A kind without a picture of its own, also one this page does not know, is the N. */
  export function pictureOf(kind: string | undefined, writing = false): Picture {
    return writing ? 'write' : PICTURES.get(kind) ?? 'nous';
  }

  const HOLD = 600; // a picture stands at least this long, so a short step does not flicker
</script>

<script lang="ts">
  import { untrack } from 'svelte';

  /** `still` is the sign of a reply that has ended: the N, small, without motion. */
  let { kind, writing = false, still = false }: { kind?: string; writing?: boolean; still?: boolean } = $props();

  const wanted = $derived(still ? 'nous' : pictureOf(kind, writing));
  let shown = $state(untrack(() => wanted));
  let since = performance.now();
  $effect(() => {
    const next = wanted;
    if (next === shown) return;
    const timer = setTimeout(() => {
      shown = next;
      since = performance.now();
    }, still ? 0 : Math.max(0, since + HOLD - performance.now()));
    return () => clearTimeout(timer);
  });

  let page: DocumentVisibilityState = $state(document.visibilityState);
  let inView = $state(true);
  let sign: SVGSVGElement;
  $effect(() => {
    if (still || typeof IntersectionObserver !== 'function') return;
    const watch = new IntersectionObserver((entries) => (inView = entries.at(-1)!.isIntersecting));
    watch.observe(sign);
    return () => watch.disconnect();
  });
</script>

<svelte:document bind:visibilityState={page} />

<!-- All pictures lie on one plate and only their opacity changes, so the change from one to the next moves nothing. -->
<svg
  bind:this={sign} viewBox="18 18 72 72" aria-hidden="true" data-picture={shown}
  class:still class:live={!still && inView && page !== 'hidden'}
>
  <rect class="plate" x="18" y="18" width="72" height="72" rx="15" />
  <g class:on={shown === 'nous'}>
    <path class="fill" d="M34 33H47L63 53H64V74H63L47 54V74H34Z" />
    <path class="fill amber" class:sway={!still} d="M63 33H76V78L69.5 68L63 78Z" />
  </g>
  {#if !still}
    <g class:on={shown === 'search'}>
      <path class="stroke" opacity="0.55" d="M34 41H74M34 54H74M34 67H60" />
      <g class="lens">
        <circle class="stroke amber glass" cx="52" cy="51" r="10" />
        <path class="stroke amber" d="M60 59L67 66" />
      </g>
    </g>
    <g class:on={shown === 'read'}>
      <path class="stroke" d="M46 41H74M46 54H74M46 67H64" />
      <path class="fill amber down" d="M32 36H40V46H32Z" />
    </g>
    <g class:on={shown === 'run'}>
      <path class="stroke" d="M35 42L47 54L35 66" />
      <path class="stroke amber caret" d="M54 66H72" />
    </g>
    <g class:on={shown === 'write'}>
      <path class="stroke" opacity="0.28" d="M34 41H74M34 54H74M34 67H62" />
      <path class="stroke w1" d="M34 41H74" />
      <path class="stroke w2" d="M34 54H74" />
      <path class="stroke amber w3" d="M34 67H62" />
    </g>
    <g class:on={shown === 'chart'}>
      <path class="fill bar b1" d="M34 58H44V74H34Z" />
      <path class="fill bar b2" d="M49 47H59V74H49Z" />
      <path class="fill amber bar b3" d="M64 34H74V74H64Z" />
    </g>
  {/if}
</svg>

<style>
  svg {
    flex: none;
    width: 40px;
    height: 40px;
  }
  .still {
    width: 24px;
    height: 24px;
  }
  g:not(.lens) { opacity: 0; }
  g.on { opacity: 1; }
  .plate { fill: var(--sign-plate); }
  .fill { fill: var(--sign-ink); }
  .fill.amber { fill: var(--sign-amber); }
  .stroke {
    fill: none;
    stroke: var(--sign-ink);
    stroke-width: 5;
    stroke-linecap: round;
    stroke-linejoin: round;
  }
  .stroke.amber { stroke: var(--sign-amber); }
  .glass { fill: var(--sign-plate); }

  /* Without motion every picture stands complete. */
  @media (prefers-reduced-motion: no-preference) {
    svg { transition: 0.2s cubic-bezier(0.16, 1, 0.3, 1); transition-property: width, height; }
    g:not(.lens) { transition: opacity 0.2s cubic-bezier(0.16, 1, 0.3, 1); }
    .sway { transform-box: fill-box; transform-origin: 50% 0; animation: sway 2.6s cubic-bezier(0.45, 0, 0.55, 1) infinite; }
    .lens { animation: lens 2.4s cubic-bezier(0.45, 0, 0.55, 1) infinite alternate; }
    .down { animation: down 3s steps(1) infinite; }
    .caret { animation: caret 1.1s steps(1) infinite; }
    .w1, .w2, .w3 { stroke-dasharray: 40; animation: w1 2.7s cubic-bezier(0.3, 0, 0.3, 1) infinite; }
    .w2 { animation-name: w2; }
    .w3 { animation-name: w3; }
    .bar { transform-box: fill-box; transform-origin: 50% 100%; animation: b1 2.7s cubic-bezier(0.3, 0, 0.3, 1) infinite; }
    .b2 { animation-name: b2; }
    .b3 { animation-name: b3; }
    /* Only the picture that is shown runs, and only in view. The one that leaves stops where it is while it fades. */
    svg:not(.live) *, g:not(.on, .lens) * { animation-play-state: paused; }
  }
  @keyframes sway {
    0%, 100% { transform: skewX(-7deg) scaleY(0.97); }
    50% { transform: skewX(7deg) scaleY(1.04); }
  }
  @keyframes lens {
    from { transform: translate(-13px, -5px); }
    to { transform: translate(13px, 7px); }
  }
  @keyframes down {
    0% { transform: none; }
    33% { transform: translateY(13px); }
    66% { transform: translateY(26px); }
  }
  @keyframes caret {
    0% { opacity: 1; }
    50% { opacity: 0; }
  }
  @keyframes w1 {
    0% { stroke-dashoffset: 40; }
    30%, 100% { stroke-dashoffset: 0; }
  }
  @keyframes w2 {
    0%, 30% { stroke-dashoffset: 40; }
    60%, 100% { stroke-dashoffset: 0; }
  }
  @keyframes w3 {
    0%, 60% { stroke-dashoffset: 40; }
    90%, 100% { stroke-dashoffset: 0; }
  }
  @keyframes b1 {
    0%, 100% { transform: scaleY(0.15); }
    30%, 85% { transform: none; }
  }
  @keyframes b2 {
    0%, 15%, 100% { transform: scaleY(0.15); }
    45%, 85% { transform: none; }
  }
  @keyframes b3 {
    0%, 30%, 100% { transform: scaleY(0.15); }
    60%, 85% { transform: none; }
  }
</style>
