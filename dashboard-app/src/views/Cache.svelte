<script lang="ts">
  import { Button } from '../lib/ui/button';
  import { fmtUtc } from '../lib/harness';
  import { apiGet } from '../lib/api';
  import { makePollStore } from '../lib/stores/registry';
  import { usePoll } from '../lib/poll';
  import { routeHref } from '../lib/router';
  import type { CacheData, CacheRow } from '../lib/types/api';
  import StatGrid from '../lib/ui/StatGrid.svelte';
  import DataTable from '../lib/ui/DataTable.svelte';
  import StaleBadge from '../lib/ui/StaleBadge.svelte';
  import Chart from '../lib/viz/Chart.svelte';
  import { tint } from '../lib/chartColors';

  // Embedded as the Model calls screen's Cache tab: that screen's header is the title, so this view drops its h1
  // (its subtitle and staleness badge stay).
  let { embedded = false }: { embedded?: boolean } = $props();

  let provider = $state('');
  let jobs = $state('conversations');
  let expanded = $state<Record<string, boolean>>({});
  const query = $derived(new URLSearchParams({ provider, jobs }).toString());
  const store = usePoll(
    makePollStore<CacheData & { query: string }>(
      async (signal) => {
        const requested = query;
        const data = await apiGet<CacheData>('/dashboard/cache?' + requested, { signal });
        return { ...data, query: requested };
      },
      30_000,
    ),
  );
  /** The page Refresh: everything this screen shows (finish review fix 8: one header order). */
  const refreshPage = () => store.refresh();

  // ── Helpers ──────────────────────────────────────────────────────────
  const rate = (n: number | null) => n == null ? 'Not reported' : n + '%';
  function formatTokens(n: number | null): string {
    if (n == null) return 'Not reported';
    if (n >= 1_000_000) return (n / 1_000_000).toFixed(1) + 'M';
    if (n >= 1_000) return (n / 1_000).toFixed(1) + 'K';
    return String(n);
  }

  function formatTime(ts: string): string {
    return fmtUtc(ts);
  }

  // ── Session table columns ─────────────────────────────────────────────
  const sessionCols = [
    { key: 'session_id_short', label: 'Session' },
    { key: 'calls', label: 'Calls' },
    { key: 'input_tokens_fmt', label: 'Input' },
    { key: 'cache_read_fmt', label: 'Cache read' },
    { key: 'hit_rate_fmt', label: 'Hit rate' },
    { key: 'breaks', label: 'Prompt changes' },
  ];

  // ── Recent calls table columns ────────────────────────────────────────
  const callCols = [
    { key: 'time_fmt', label: 'Time' },
    { key: 'session_short', label: 'Session' },
    { key: 'turn', label: 'Turn' },
    { key: 'model', label: 'Model' },
    { key: 'input_fmt', label: 'Input' },
    { key: 'cache_read_fmt', label: 'Cache read' },
    { key: 'hit_rate_fmt', label: 'Hit rate' },
    { key: 'break_fmt', label: 'Prompt changed' },
  ];
</script>

{#snippet metrics(row: CacheRow)}
  <td data-label="Calls">{row.calls.toLocaleString()}</td>
  <td data-label="Input">{formatTokens(row.input_tokens)}</td>
  <td data-label="Cache read">{formatTokens(row.cache_read)}</td>
  <td data-label="Share">{rate(row.hit_rate)}</td>
  <td data-label="Reported">{row.reported} of {row.calls}</td>
{/snippet}

<header class="view-head">
  <div>
    {#if !embedded}<h1>Cache</h1>{/if}
    <p class="subtitle">How the API cache performs across the latest 200 log entries.</p>
  </div>
  <div class="head-right">
    <StaleBadge state={$store} />
    <Button variant="outline" size="lg" class="px-4 max-md:min-h-11" onclick={() => void refreshPage()} disabled={$store.loading}>{$store.loading ? 'Loading…' : 'Refresh'}</Button>
  </div>
</header>

<div class="filters">
  <label>Provider
    <select value={provider} onchange={e => { provider = e.currentTarget.value; void refreshPage(); }}>
      <option value="">All providers</option>
      {#each $store.data?.provider_names ?? [] as name}<option value={name}>{name}</option>{/each}
    </select>
  </label>
  <label>Jobs
    <select value={jobs} onchange={e => { jobs = e.currentTarget.value; void refreshPage(); }}>
      <option value="conversations">Conversations</option>
      <option value="all">All jobs</option>
    </select>
  </label>
</div>

{#if $store.data && $store.data.query === query}
  {@const d = $store.data}
  {@const s = d.summary}
  {@const reportedInput = s.reported_input ?? (s.reported == null ? s.total_input_tokens : 0)}
  <section class="table-card providers">
    <h2>Cache use by provider</h2>
    <p class="subtitle">Share uses only calls that reported cache reads. Select a provider name to see its models.</p>
    <table aria-label="Cache use by provider and model">
      <thead><tr><th>Provider</th><th>Calls</th><th>Input</th><th>Cache read</th><th>Share</th><th>Reported</th></tr></thead>
      {#each d.providers ?? [] as row (row.name)}
        <tbody>
          <tr>
            <th scope="row">
              {#if row.models.length}
                <button type="button" aria-expanded={!!expanded[row.name]} onclick={() => expanded[row.name] = !expanded[row.name]}>{row.name}</button>
              {:else}{row.name}{/if}
              {#if row.mean_ms != null}<small>{(row.mean_ms / 1000).toFixed(2)} s per call at home</small>{/if}
            </th>
            {@render metrics(row)}
          </tr>
          {#if expanded[row.name]}
            {#each row.models as model}
              <tr class="model">
                <th scope="row">{model.name}
                  {#if model.mean_ms != null}<small>{(model.mean_ms / 1000).toFixed(2)} s per call</small>{/if}
                </th>
                {@render metrics(model)}
              </tr>
            {/each}
          {/if}
        </tbody>
      {/each}
    </table>
  </section>

  <StatGrid stats={[
    { label: 'Total API calls',         value: s.total_calls.toLocaleString() },
    { label: 'Cache hit rate',           value: rate(s.overall_hit_rate) },
    { label: 'Tokens read from cache', value: formatTokens(s.total_cache_read) },
    { label: 'Prompt changes',             value: s.total_breaks.toLocaleString() + ' (' + s.break_rate + '%)' },
  ]} />

  <!-- Row 2: two charts side by side -->
  <div class="chart-row">
    <section class="chart-card">
      <h2>Token breakdown</h2>
      {#if s.total_cache_read != null && reportedInput > 0}
      <Chart
        type="doughnut"
        data={{
          labels: ['Cache read', 'Other input', 'Cache use unknown'],
          datasets: [{
            data: [s.total_cache_read, reportedInput - s.total_cache_read, s.total_input_tokens - reportedInput],
            backgroundColor: ['var(--hit-good)', 'var(--cache-blue)', 'var(--cache-grey)'],
            borderWidth: 0,
          }],
        }}
        options={{ cutout: '60%', plugins: { legend: { position: 'bottom' } } }}
        height="240px"
      />
      {:else}<p class="empty">Cache reads not reported</p>{/if}
      <p class="subtitle">Cache writes {formatTokens(s.total_cache_created)}</p>
    </section>

    <section class="chart-card">
      <h2>What changed in the prompt</h2>
      <p class="subtitle">Nous compares the start of each prompt. A change here does not confirm a cache miss.</p>
      {#if Object.keys(d.break_components).length > 0}
        <Chart
          type="bar"
          data={{
            labels: Object.keys(d.break_components),
            datasets: [{
              label: 'Changes',
              data: Object.values(d.break_components),
              backgroundColor: [5, 6, 1, 2, 3, 4, 9, 10].map((n) => `var(--series-${n})`),
              borderWidth: 0,
            }],
          }}
          options={{
            indexAxis: 'y',
            scales: { x: { beginAtZero: true, ticks: { precision: 0 }, grid: { display: false } }, y: { grid: { display: false } } },
            plugins: { legend: { display: false } },
          }}
          height="240px"
        />
      {:else}
        <p class="empty">No prompt changes recorded</p>
      {/if}
    </section>
  </div>

  <!-- Row 3: efficiency timeline -->
  <section class="chart-card">
    <h2>Efficiency timeline</h2>
    {#if d.timeline.length > 0}
      {@const sorted = [...d.timeline].reverse()}
      <Chart
        type="line"
        data={{
          labels: sorted.map((t) => formatTime(t.timestamp)),
          datasets: [{
            label: 'Hit rate %',
            data: sorted.map((t) => t.hit_rate),
            borderColor: 'var(--hit-good)',
            backgroundColor: tint('--hit-good', 0.1),
            fill: true,
            borderWidth: 2,
            pointRadius: 2,
            pointHoverRadius: 5,
          }],
        }}
        options={{
          scales: {
            x: { grid: { display: false } },
            y: { beginAtZero: true, max: 100, ticks: { callback: (v: number) => v + '%' } },
          },
          plugins: { legend: { display: false } },
        }}
        height="200px"
      />
    {:else}
      <p class="empty">No timeline data</p>
    {/if}
  </section>

  <!-- Row 4: sessions table -->
  <section class="table-card">
    <h2>Sessions</h2>
    {#if d.sessions.length > 0}
      <DataTable
        columns={sessionCols}
        rows={d.sessions.map((r) => ({
          ...r,
          session_id_short: (r.session_id ?? '').slice(0, 8) || '—',
          input_tokens_fmt: formatTokens(r.input_tokens),
          cache_read_fmt: formatTokens(r.cache_read),
          hit_rate_fmt: rate(r.hit_rate),
        }))}
        mode="cards"
        rowKey={(r) => r.session_id ?? '—'}
      />
    {:else}
      <p class="empty">No session data available</p>
    {/if}
  </section>

  <!-- Row 5: recent calls table -->
  <section class="table-card">
    <h2>Recent calls</h2>
    {#if d.timeline.length > 0}
      <DataTable
        columns={callCols}
        rows={d.timeline.slice(0, 20).map((c) => ({
          ...c,
          time_fmt: formatTime(c.timestamp),
          session_short: (c.session_id ?? '').slice(0, 8) || '—',
          input_fmt: formatTokens(c.input_tokens),
          cache_read_fmt: formatTokens(c.cache_read),
          hit_rate_fmt: rate(c.hit_rate),
          break_fmt: c.cache_break ? 'yes' : '',
        }))}
        mode="cards"
        rowKey={(_, i) => String(i)}
      >
        {#snippet cell(r, c)}
          {#if c.key === 'time_fmt' && r.id}
            <a class="call-link" href={routeHref('model-calls', ['c', r.id])} aria-label={`Open the call at ${r.time_fmt}`}>{r.time_fmt}</a>
          {:else}
            {r[c.key]}
          {/if}
        {/snippet}
      </DataTable>
    {:else}
      <p class="empty">No recent API calls</p>
    {/if}
  </section>

{:else if $store.error}
  <p class="status-msg error">Failed to load cache data — retrying…</p>
{:else}
  <p class="status-msg">Loading…</p>
{/if}

<style>
  .filters {display:flex; gap:1rem; flex-wrap:wrap;}
  .filters label {display:grid; gap:.35rem; min-width:0; font-size:.875rem; font-weight:600;}
  select {min-height:2.75rem; padding:.5rem .75rem; color:var(--text); background:var(--surface); border:1px solid var(--border); border-radius:.5rem; max-width:100%;}
  .providers {margin-bottom:1rem;}
  .providers button::after {content:' +';}
  .providers button[aria-expanded=true]::after {content:' −';}
  table {width:100%; border-collapse:collapse; font-size:.875rem; font-variant-numeric:tabular-nums; margin-top:.7rem;}
  th, td {text-align:right; padding:.6rem .5rem; border-bottom:1px solid var(--border);}
  th:first-child {text-align:left; max-width:17rem; overflow-wrap:anywhere;}
  thead, small, .model th {color:var(--muted);}
  small {display:block; font-weight:400;}
  .model th {padding-left:1.5rem; font-weight:500;}
  tbody button {color:var(--accent-text); text-decoration:underline; text-underline-offset:.2em; min-height:2.75rem; font-weight:600; text-align:left; cursor:pointer;}
  @media (max-width: 800px) {
    .filters label {flex:1 1 8rem; grid-template-columns:minmax(0,1fr);}
    .filters select {width:100%; min-width:0;}
    table, tbody {display:block;}
    thead {position:absolute; width:1px; height:1px; overflow:hidden; clip-path:inset(50%);}
    tr {display:grid; grid-template-columns:repeat(3,minmax(0,1fr)); gap:.55rem; border-top:1px solid var(--border); padding:.5rem 0 .85rem;}
    th:first-child {grid-column:1/-1; max-width:none;}
    th, td {padding:0; text-align:left; border:0; overflow-wrap:anywhere;}
    td::before {content:attr(data-label); display:block; color:var(--muted); font-size:.75rem;}
    .model {margin-left:.5rem; border-left:2px solid var(--border); padding-left:.75rem;}
    .model th {padding-left:0;}
    .view-head {flex-wrap:wrap;}
  }
  .head-right { display: flex; align-items: center; gap: 0.75rem; flex-wrap: wrap; }
  .view-head {
    display: flex;
    align-items: flex-start;
    justify-content: space-between;
    gap: 1rem;
    margin-bottom: 1.25rem;
  }

  h1 {
    font-size: 1.4rem;
    font-weight: 700;
    color: var(--text);
    margin: 0 0 0.125rem;
  }

  .subtitle {
    font-size: 0.8125rem;
    color: var(--muted);
    margin: 0;
  }

  h2 {
    font-size: 0.875rem;
    font-weight: 600;
    color: var(--text);
    margin: 0 0 0.75rem;
  }

  .chart-row {
    display: grid;
    grid-template-columns: repeat(2, minmax(0, 1fr));
    gap: 1rem;
    margin-top: 1rem;
  }

  @media (max-width: 640px) {
    .chart-row {
      grid-template-columns: minmax(0, 1fr);
    }
  }

  .chart-card,
  .table-card {
    min-width: 0;
    background: var(--surface);
    border: var(--card-border);
    border-radius: var(--card-radius);
    box-shadow: var(--card-shadow);
    padding: 1rem;
    margin-top: 1rem;
  }

  .call-link {
    color: var(--accent-text);
  }

  .empty {
    color: var(--muted);
    font-size: 0.875rem;
    padding: 1.5rem 0;
    text-align: center;
    margin: 0;
  }

  .status-msg {
    color: var(--muted);
    font-size: 0.9375rem;
    padding: 3rem 2rem;
    text-align: center;
  }

  .status-msg.error {
    color: var(--err-text);
  }
</style>
