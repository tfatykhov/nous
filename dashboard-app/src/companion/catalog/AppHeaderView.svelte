<script lang="ts">
  // Keep the last successful update readable while CardWork announces activity below the card.
  import { store } from '../store.svelte';
  import { resolveDynamic, toDisplayString } from '../functions';
  import { formatFreshness } from '../freshness';
  import type { Scope } from '../pointer';
  import type { A2uiComponent } from '../store.svelte';

  let {
    surfaceId,
    comp,
    scope = null,
  }: {
    surfaceId: string;
    comp: A2uiComponent;
    scope?: Scope | null;
    depth?: number;
    ancestors?: readonly string[];
  } = $props();

  let nowMs = $state(Date.now());

  const dataModel = $derived(store.surfaces[surfaceId]?.dataModel ?? {});
  const ctx = $derived({ dataModel, scope });
  const title = $derived(toDisplayString(resolveDynamic(comp.title, ctx)));
  const subtitle = $derived(toDisplayString(resolveDynamic(comp.subtitle, ctx)));
  const composedAt = $derived(toDisplayString(resolveDynamic(comp.composedAt, ctx)));
  const staleAfterS = $derived(typeof comp.staleAfterS === 'number' ? comp.staleAfterS : 3600);
  const freshness = $derived(formatFreshness(composedAt, nowMs, staleAfterS));
  // F096 §4.4 — the data-reach line ("data through 2026-09-01"): the stamp
  // says when the app was composed, the note says how far the data reaches.
  const note = $derived(toDisplayString(resolveDynamic(comp.note, ctx)));

  $effect(() => {
    const timer = setInterval(() => nowMs = Date.now(), 30_000);
    return () => clearInterval(timer);
  });
</script>

<svelte:document onvisibilitychange={() => (nowMs = Date.now())} />

<header class="app-header">
  <div class="titles">
    <h2>{title}</h2>
    {#if subtitle}
      <p class="subtitle">{subtitle}</p>
    {/if}
  </div>
  <span class="meta">
    <span class="stamp" class:stale={freshness.stale}>{freshness.label}</span>
    {#if note}<span class="note">{note}</span>{/if}
  </span>
</header>

<style>
  .app-header {
    display: flex;
    align-items: baseline;
    justify-content: space-between;
    gap: 0.8rem;
    flex-wrap: wrap;
  }
  h2 {
    margin: 0;
    font-size: 1.15rem;
    line-height: 1.3;
  }
  .subtitle {
    margin: 0.15rem 0 0;
    color: var(--muted);
    font-size: 0.88rem;
  }
  .meta {
    display: flex;
    flex-direction: column;
    align-items: flex-end;
    text-align: right;
  }
  .stamp {
    color: var(--muted);
    font-size: 0.75rem;
    white-space: nowrap;
    display: inline-flex;
    align-items: center;
    gap: 0.35rem;
  }
  .stamp.stale {
    color: var(--warn);
  }
  .note { color: var(--muted); font-size: .8125rem; }
</style>
