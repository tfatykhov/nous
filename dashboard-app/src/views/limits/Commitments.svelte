<script lang="ts">
  import { apiGet } from '../../lib/api';
  import { readAtText, readEntries } from '../../lib/autonomy_settings';
  import { fmtUtc } from '../../lib/harness';
  import { usePoll } from '../../lib/poll';
  import { routeHref } from '../../lib/router';
  import { makePollStore } from '../../lib/stores/registry';
  import { Button } from '../../lib/ui/button';
  import Settings from '../Settings.svelte';
  import LimitsTab from './LimitsTab.svelte';
  import OwnerSends from './OwnerSends.svelte';

  const labels = {
    waiting_on_you: 'Waiting on you', not_due: 'Not due yet', overdue_unhandled: 'Overdue and unhandled',
    covered: 'Covered by later work', woken_running: 'Work in progress', woken_done: 'Work completed',
    woken_failed: 'Work incomplete, failed or cancelled', reminded: 'Reminded',
  };
  const reasons: Record<string, string> = {
    owner_done: 'You marked done', agent_done: 'Nous marked done', owner_drop: 'You dropped',
    agent_drop: 'Nous dropped', unspecified: 'No reason recorded', repeat: 'Same as an earlier promise',
  };
  type Check = { key: string; label: string; ok: boolean; detail: string; fix: string };
  type Counts = Record<keyof typeof labels, number> & { closed_30d: Record<string, number> };
  type Status = {
    checks: Check[]; can_act: boolean; last_check_at: string | null; next_check_at: string | null;
    in_quiet_hours: boolean; quiet_start: number; quiet_end: number; wakes_today: number; wakes_limit: number;
    counts: Counts & { background: number; work_ended: number };
    reports: { on: boolean; since: string | null; counts: Counts };
  };

  const status = usePoll(makePollStore((signal) => apiGet<Status>('/commitments/status', { signal }), 30_000));
  const entries = usePoll(makePollStore(readEntries, 0));
  let read = $state(0);
  const refresh = async () => {
    read += 1;
    await Promise.all([status.refresh(), entries.refresh()]);
  };
  const updateStatus = () => void status.refresh();
  const hour = (n: number) => String(n).padStart(2, '0') + ':00';
  let data = $derived($status.data);
  let failed = $derived(data?.checks.filter((c) => !c.ok) ?? []);
  let editable = $derived($entries.data?.enabled && $entries.data.loaded !== false);
  let enabled = $derived(editable && $entries.data?.entries?.find((row) => row.key === 'promise_wake_mode')?.value === 'on');
  let blocked = $derived(enabled && data && !data.can_act);
</script>

{#snippet totals(counts: Counts)}
  <dl>
    {#each Object.entries(labels) as [key, label]}
      <div><dt>{label}</dt><dd>{counts[key as keyof typeof labels]}</dd></div>
    {/each}
  </dl>
  <h4>Closed in the last 30 days</h4>
  {#if Object.keys(counts.closed_30d).length}
    <dl>
      {#each Object.entries(counts.closed_30d) as [reason, count]}
        <div><dt>{reasons[reason] ?? reason.replaceAll('_', ' ')}</dt><dd>{count}</dd></div>
      {/each}
    </dl>
  {:else}<p>No promises closed in this period.</p>{/if}
{/snippet}

{#snippet issue(check: Check)}
  <li>
    <strong>{check.label}</strong>
    {check.detail}
    {#if check.fix === 'promise_wake_mode' || check.fix === 'promise_wake_max_per_day'}
      {#if editable}
        {@const mode = check.fix === 'promise_wake_mode'}
        <button class="jump" onclick={() => document.getElementById(mode ? 'ent-promise_wake_mode-off' : 'lim-i.promise_wake_max_per_day')?.focus()}>
          {mode ? 'Change Act on overdue promises' : 'Change the daily limit'}
        </button>
      {:else}
        Dashboard settings must be available to change this.
      {/if}
    {:else}
      Check {check.fix}.
    {/if}
  </li>
{/snippet}

<header class="head">
  <h2>Commitments</h2>
  <div class="head">
    {#if $status.lastUpdated !== null}<p class="read">{readAtText($status.lastUpdated)}</p>{/if}
    <Button variant="outline" size="sm" class="max-md:min-h-11 max-md:px-4" disabled={$status.loading}
      onclick={() => void refresh()}>{$status.loading ? 'Reading…' : $status.error ? 'Retry' : 'Refresh'}</Button>
  </div>
</header>
{#if $status.error}
  <p role="alert">Could not read commitment status. {data ? 'Showing the last successful check.' : 'Retry to check whether Nous can act.'}</p>
{:else if !data}
  <p role="status">Checking whether Nous can follow up…</p>
{/if}

<div class="layout">
  <div class="controls">
    {#if data}
      <section class="panel" aria-labelledby="commit-ready">
        <div class="head">
          <h3 id="commit-ready">Status</h3>
          <strong class="badge" class:warning={!data.can_act}>
            {#if !data.can_act}{enabled ? 'Cannot start work' : 'Automatic work unavailable'}
            {:else if data.in_quiet_hours}Waiting for quiet hours to end
            {:else if data.wakes_today >= data.wakes_limit}Daily limit reached
            {:else}Ready to act{/if}
          </strong>
        </div>
        {#if data.last_check_at}
          <p>Last check {fmtUtc(data.last_check_at)}.{#if data.next_check_at}{' '}Next check {fmtUtc(data.next_check_at)}.{/if}</p>
        {:else}
          <p>No check has finished since startup.</p>
        {/if}
        <p>Nous started work on {data.wakes_today} of {data.wakes_limit} promises allowed today (UTC).</p>
        <p>{#if data.quiet_start === data.quiet_end}Quiet hours are off.{:else}
          Quiet hours {hour(data.quiet_start)} to {hour(data.quiet_end)} UTC.{/if}
          <a href={routeHref('settings', ['heartbeat-alerts-and-companion', 'heartbeat'])}>Heartbeat settings</a>
        </p>
        {#if !blocked && failed.length}
          <ul class="issues">{#each failed as check (check.key)}{@render issue(check)}{/each}</ul>
        {/if}
        <details>
          <summary>Read all {data.checks.length} checks</summary>
          <ul class="checks">
            {#each data.checks as check (check.key)}
              <li><span>{check.label}. {check.detail}</span><strong class:warning={!check.ok}>{check.ok ? 'Ready' : 'Needs attention'}</strong></li>
            {/each}
          </ul>
        </details>
      </section>
    {/if}
    <OwnerSends commitments answer={$entries.data} error={$entries.error} {refresh}>
      {#if blocked}
        <div role="status" class="blockers">
          <strong>Automatic work is on, but Nous cannot start it yet.</strong>
          <ul class="issues">{#each failed as check (check.key)}{@render issue(check)}{/each}</ul>
        </div>
      {/if}
    </OwnerSends>
    {#if editable}
      <LimitsTab commitments {read} onSaved={updateStatus} />
      <Settings commitments {read} onSaved={updateStatus} />
    {:else if $entries.data?.message}
      <p role="alert">{$entries.data.message}</p>
    {/if}
  </div>

  {#if data}
    <div class="panel totals">
      <section aria-labelledby="commit-chats">
        <h3 id="commit-chats">From chats</h3>
        <p>Since the watcher’s start date. A promise can appear in more than one count.</p>
        {@render totals(data.counts)}
      </section>
      <section aria-labelledby="commit-reports">
        <h3 id="commit-reports">From workflow reports</h3>
        {#if data.reports?.on}
          {#if data.reports.since}<p>Following reports since {fmtUtc(data.reports.since)}.</p>{/if}
          {@render totals(data.reports.counts)}
        {:else}
          <p>Not followed up. Switch it on above.</p>
        {/if}
      </section>
      <section aria-labelledby="commit-background">
        <h3 id="commit-background">From other background work (not watched)</h3>
        <dl><div><dt>Still open</dt><dd>{data.counts.background}</dd></div></dl>
        <h4>Closed in the last 30 days</h4>
        <dl><div><dt>Its work ended</dt><dd>{data.counts.work_ended ?? 0}</dd></div></dl>
      </section>
    </div>
  {/if}
</div>

<style>
  .layout { display: grid; grid-template-columns: minmax(0, 1fr) minmax(17rem, 32%); gap: 1rem; align-items: start; }
  .controls { display: grid; grid-template-columns: minmax(0, 1fr); gap: 1rem; min-width: 0; }
  .head { display: flex; align-items: center; justify-content: space-between; gap: 0.5rem; flex-wrap: wrap; }
  h2 { font-size: 1.0625rem; margin: 0; }
  h3 { font-size: 0.9375rem; font-weight: 650; margin: 0; }
  .panel { padding: 1.125rem 1.25rem; background: var(--surface); box-shadow: var(--card-shadow);
    border: var(--card-border); border-radius: var(--card-radius); min-width: 0; overflow-wrap: anywhere; }
  .panel, p, .blockers { font-size: 0.8125rem; line-height: 1.5; }
  p { margin: 0.375rem 0 0; color: var(--muted); }
  .read { font-size: 0.75rem; margin: 0; font-variant-numeric: tabular-nums; }
  .badge { border-radius: var(--ctl-radius); padding: 0.2rem 0.65rem; font-size: 0.75rem; background: var(--ok-bg); color: var(--ok-text); }
  .badge.warning, .blockers, [role="alert"] { background: var(--warn-bg); color: var(--warn-text); }
  .blockers { margin-block: 0.25rem 0.5rem; }
  .blockers, [role="alert"] { padding: 0.75rem; border-radius: var(--card-radius-sm); overflow-wrap: anywhere; }
  .jump, a, summary { color: var(--accent-text); cursor: pointer; text-decoration: underline; text-underline-offset: 0.15em; }
  .jump { border: 0; padding: 0; font: inherit; background: none; }
  details { margin-top: 0.875rem; }
  summary { font-weight: 600; }
  ul, dl { list-style: none; padding: 0; margin: 0.625rem 0 0; }
  .checks li, dl div { display: flex; justify-content: space-between; gap: 0.75rem; border-top: 1px solid var(--border); padding: 0.5rem 0; }
  .checks strong { color: var(--ok-text); font-size: 0.75rem; flex-shrink: 0; }
  .checks strong.warning, .issues strong { color: var(--warn-text); }
  .issues li + li { margin-top: 0.5rem; }
  .issues strong { display: block; }
  dd { flex-shrink: 0; white-space: nowrap; font-weight: 650; margin: 0; font-variant-numeric: tabular-nums; }
  .totals section + section { margin-top: 1.75rem; }
  h4 { font-weight: 650; margin: 0.875rem 0 0; }
  @media (max-width: 1160px) { .layout { grid-template-columns: minmax(0, 1fr); } }
  @media (max-width: 768px) {
    .jump, a, summary { display: block; padding: 0.75rem 0; }
    .checks li { flex-direction: column; gap: 0.125rem; }
  }
</style>
