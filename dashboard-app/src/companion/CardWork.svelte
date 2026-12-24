<script lang="ts">
  import { store } from './store.svelte';
  import { activityLabel, DONE_FLASH_MS, formatElapsed, pendingActionOf } from './activity';
  import WorkSign from './WorkSign.svelte';

  let { surfaceId, row = false }: { surfaceId: string; row?: boolean } = $props();
  let now = $state(Date.now());
  const meta = $derived(store.surfaces[surfaceId]?.dataModel.meta as Record<string, unknown> | undefined);
  const pending = $derived(pendingActionOf(meta));
  const local = $derived(store.activity[surfaceId]);
  const done = $derived(store.doneAt[surfaceId]);
  const last = $derived(store.lastWork[surfaceId]);
  const active = $derived(store.visibleActivity(surfaceId, now));
  const step = $derived(store.cardSteps[surfaceId]);
  const current = $derived(pending && step?.taskId === pending.key ? step.step : null);
  const label = $derived(active ? activityLabel(active.kind, active.label ?? pending?.label) : '');
  const problem = $derived.by(() => {
    if (local || active) return '';
    if (store.problems[surfaceId]) return store.problems[surfaceId];
    const dismissed = store.dismissed[surfaceId];
    if (typeof meta?.actionError === 'string' && meta.actionError && meta.actionError !== dismissed) {
      return meta.actionError;
    }
    return pending && pending.key !== dismissed ? 'No update came' : '';
  });
  const success = $derived(!local && !active && !problem && last && done && now < done + DONE_FLASH_MS);
  const result = $derived(problem ? (problem === 'No update came' ? problem : 'Update failed') : success ? 'Updated' : '');
  const announcement = $derived(active ? label + '. Nous is working' : result + (problem && problem !== result ? '. ' + problem : ''));

  $effect(() => {
    // Re-read the clock on a new start or completion, even after a long idle interval.
    const deadline = pending ? Date.parse(pending.at) + pending.staleMs : 0;
    const until = local ? Infinity : Math.max(deadline || 0, (done || 0) + DONE_FLASH_MS);
    now = Date.now();
    if (!(until > Date.now())) return;
    const timer = setInterval(() => {
      now = Date.now();
      if (now >= until) clearInterval(timer);
    }, 1000);
    return () => clearInterval(timer);
  });
</script>

{#if row}
  {#if active}
    <span class="working-row"><WorkSign kind={current?.kind} />Nous is working</span>
  {/if}
{:else}
  <span class="sr-only" role="status" aria-live="polite" aria-atomic="true">{announcement}</span>
  {#if active || result}
    <div class="work-bar" class:working={active} class:failed={problem} class:done={success}>
      <WorkSign kind={current?.kind} still={!active} />
      <div class="words">
        <strong>{active ? label : result}</strong>
        {#if active}
          <span>{current?.label || 'Nous is working'}</span>
        {:else if problem}
          <span>{problem === result ? last?.label || pending?.label || 'Try again.' : problem}</span>
        {:else if last}
          <span>{last.label}, {formatElapsed(done - last.startedAt)}</span>
        {/if}
      </div>
      {#if active}
        <span class="elapsed" aria-hidden="true">{formatElapsed(now - active.startedAt)}</span>
        <span class="track" aria-hidden="true"></span>
      {:else if problem}
        <button type="button" onclick={() => store.dismissProblem(surfaceId)}>Close</button>
      {/if}
    </div>
  {/if}
{/if}

<style>
  .sr-only {
    position: absolute;
    width: 1px;
    height: 1px;
    clip-path: inset(50%);
    overflow: hidden;
  }
  .working-row {
    display: flex;
    gap: .375rem;
    align-items: center;
    font-size: .8125rem;
    font-weight: 500;
  }
  .working-row :global(svg) { width: 1.375rem; height: 1.375rem; }
  /* Stay in the card's flow so its final control can scroll clear. Sticky respects the chat scrollport. */
  .work-bar {
    position: sticky;
    bottom: max(.75rem, env(safe-area-inset-bottom));
    z-index: 2;
    display: flex;
    align-items: center;
    gap: .75rem;
    margin-top: 1rem;
    padding: .75rem;
    background: var(--surface);
    color: var(--text);
    border-radius: var(--radius);
    border: 1px solid var(--border);
    overflow: hidden;
  }
  @media (min-height: 481px) {
    .work-bar { bottom: calc(var(--composer-height, 0px) + max(.75rem, env(safe-area-inset-bottom))); }
  }
  .work-bar.working {
    background: var(--work-bg, var(--surface));
    border-color: var(--work-bg, var(--surface));
    color: var(--work-text, var(--text));
  }
  .work-bar > :global(svg) { width: 44px; height: 44px; }
  .working > :global(svg) { --sign-plate: var(--work-plate, var(--accent)); }
  .words { min-width: 0; flex: 1; overflow-wrap: anywhere; line-height: 1.35; }
  .words strong { display: block; font-size: .9375rem; font-weight: 600; }
  .words span { display: block; margin-top: .125rem; font-size: .875rem; }
  .working .words span { color: var(--work-step, var(--text)); }
  .elapsed { font-family: var(--font-numeric); font-stretch: var(--figure-stretch); font-variant-numeric: tabular-nums; white-space: nowrap; font-size: .875rem; }
  .track {
    position: absolute;
    inset: auto 0 0;
    height: 3px;
    background: color-mix(in srgb, var(--work-step, var(--text)) 20%, transparent);
  }
  .track::after {
    content: '';
    display: block;
    height: 100%;
    width: 26%;
    background: var(--sign-amber);
    border-radius: var(--radius-sm);
    animation: sweep 1.7s ease-in-out infinite alternate;
  }
  @keyframes sweep { to { transform: translateX(285%); } }
  @media (prefers-reduced-motion: reduce) {
    .track::after { animation: none; transform: translateX(142%); }
  }
  button {
    flex: none;
    min-width: 44px;
    min-height: 44px;
    padding: .45rem .875rem;
    font: inherit;
    font-size: .875rem;
    font-weight: 500;
    background: var(--ctl-bg);
    border: 1px solid var(--muted);
    border-radius: var(--ctl-radius);
    color: var(--text);
    cursor: pointer;
  }
  button:hover { background: var(--surface-hover); }
  button:focus-visible { outline: 2px solid var(--accent); outline-offset: 2px; }
</style>
