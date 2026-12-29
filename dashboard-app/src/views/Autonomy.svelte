<script lang="ts">
  import { untrack } from 'svelte';
  import { Button } from '../lib/ui/button';
  import { apiGet } from '../lib/api';
  import { combinePolls } from '../lib/pollBadge';
  import { makePollStore } from '../lib/stores/registry';
  import { usePoll } from '../lib/poll';
  import type { AutonomyData, GuardRecord, GuardReason, GuardSignal, InventoryTool, JobFixRow, LoopNumbersData, ScoreStats, VerifiedShare } from '../lib/types/api';
  import StaleBadge from '../lib/ui/StaleBadge.svelte';
  import OutsideJudge from './autonomy/OutsideJudge.svelte';
  import SecondJudge from './autonomy/SecondJudge.svelte';
  import FilterBar from '../lib/ui/FilterBar.svelte';
  import DataTable from '../lib/ui/DataTable.svelte';
  import { fmtWhen, FLAG_GLOSS } from '../lib/harness';
  import {
    bars, count, coverageFrom, pct, score, scorerHealth, settledSpan, OUTCOMES, OUTCOME_LABEL, ROLLUP_LABEL, CONTEXT_LABEL, LEVEL_LABEL,
    fixBaseline, fixLatest, fixOutcome, fixState, FIX_TEXTS, FIX_TRIGGER_LABEL, FIX_VERDICT_LABEL,
    loopRow, tokens, LOOP_COLUMNS, LOOP_UNITS,
  } from '../lib/autonomy';

  // GET /dashboard/autonomy: how tasks score, where the owner's attention goes,
  // and what the agent does without asking. Read-only, like the endpoint.
  let days = $state('7');
  const store = usePoll(
    makePollStore<AutonomyData>(
      (signal) => apiGet<AutonomyData>(`/dashboard/autonomy?days=${days}`, { signal }),
      60_000,
    ),
  );
  // GET /dashboard/loop-numbers: what a finished job costs. A store of its own, so a failure here never blanks the page.
  // With NOUS_LOOP_NUMBERS_ENABLED off it answers {enabled: false}: the panel is not shown and the store asks nothing
  // more until the page is loaded again.
  const loopStore = usePoll(
    makePollStore<LoopNumbersData>(
      (signal) => apiGet<LoopNumbersData>(`/dashboard/loop-numbers?days=${days}`, { signal }),
      60_000,
    ),
  );
  const loopOff = $derived($loopStore.data?.enabled === false);
  const loopShown = $derived($loopStore.data?.enabled === true);
  $effect(() => { if (loopOff) loopStore.stop(); });
  // F118: the outside judge's panel reads the page's window and asks again when this number moves.
  let judgeTick = $state(0);
  /** The page Refresh: everything this screen shows (finish review fix 8: one header order). */
  const refreshPage = () => {
    judgeTick += 1;
    return Promise.all([store.refresh(), ...(loopOff ? [] : [loopStore.refresh()])]);
  };
  /** One badge: the scores', and the job costs' too only while their panel is shown (oldest update, what failed). */
  const pagePoll = $derived(combinePolls({ scores: $store, ...(loopShown ? { 'job costs': $loopStore } : {}) }));
  let first = true;
  $effect(() => {
    void days;
    if (first) { first = false; return; }
    void store.refresh();
    if (!untrack(() => loopOff)) void loopStore.refresh();
  });

  // Bar, swatch and share colours are tokens, set on the element as --fill and painted by the stylesheet. An outcome bar
  // sits beside its label; the shares have a legend and an accessible name.
  /** A job fix's state as a status pill: in progress is info, the rest by its tone. */
  const FIX_PILL: Record<string, string> = { live: 'info', ok: 'ok', warn: 'warn', muted: 'neutral' };
  const OUTCOME_TOKEN: Record<string, string> = {
    done_verified: '--green', done_checked: '--series-2', done_self: '--series-1', partial: '--warn-text', failed: '--red', not_scored: '--muted',
  };
  const CONTEXT_TOKEN: Record<string, string> = { owner_present: '--series-1', approved: '--series-2', autonomous: '--series-4' };
  const fill = (token: string | undefined) => `var(${token ?? '--muted'})`;
  const CONTEXTS = ['owner_present', 'approved', 'autonomous'] as const;

  const outcomeBars = (byOutcome: Record<string, number>) => bars(OUTCOMES.map((o) => [o, byOutcome[o] ?? 0]));
  const verifiedRows = (d: AutonomyData): [string, VerifiedShare][] => [
    ['Provisional', d.task_scores.headline.verified_share.provisional],
    ['Settled', d.task_scores.headline.verified_share.settled],
  ];
  const statRows = (d: AutonomyData): [string, ScoreStats][] => [
    ['Provisional', d.task_scores.subtasks.provisional],
    ['Settled', d.task_scores.subtasks.settled],
  ];
  const successes = (t: InventoryTool) => t.by_context.owner_present + t.by_context.approved + t.by_context.autonomous;
  const share = (t: InventoryTool, k: (typeof CONTEXTS)[number]) => {
    const n = successes(t);
    return n ? Math.round((t.by_context[k] / n) * 100) : 0;
  };

  const toolCols = [
    { key: 'tool', label: 'Tool' },
    { key: 'runs', label: 'Runs' },
    { key: 'who', label: 'Who was there' },
    { key: 'level', label: 'Level' },
    { key: 'undo', label: 'Undoable' },
  ];
  const fixCols = [
    { key: 'job', label: 'Job' },
    { key: 'state', label: 'State' },
    { key: 'why', label: 'Why it was checked' },
    { key: 'outcome', label: 'Where it stands' },
    { key: 'when', label: 'Latest' },
  ];
  // F107 run guards: nous/handlers/schedule_guard.py's reasons and acted_signals kinds, in its order.
  const GUARD_REASON_LABEL: Record<GuardReason, string> = {
    output: 'Output', stderr: 'stderr', exit: 'Exit code', timeout: 'Timeout', error: 'Error', not_allowlisted: 'Not allowlisted',
    invalid: 'Refused (invalid)',
  };
  // schedule_guard.ACTING_SIGNALS: report, inbox and push come with every completed run, so only these make a miss.
  const GUARD_ACTING: GuardSignal[] = ['finding', 'ledger'];
  const guardMode = (mode: string | null) =>
    mode === 'shadow' ? 'Shadow' : mode === 'skip' ? 'Skip' : `Unknown mode: ${mode ?? '—'}`;
  // An unresolved guard ran nothing, so its record has no mode by design: not an unknown one.
  const recordMode = (r: GuardRecord) => (r.reason === 'not_allowlisted' || r.reason === 'invalid' ? '—' : guardMode(r.mode));
  const guardOutcome = (r: GuardRecord) =>
    r.kind === 'skipped' ? 'Skipped the turn'
      : r.kind === 'would_skip' ? 'Would have skipped'
        : `Fell through: ${r.reason ? GUARD_REASON_LABEL[r.reason] ?? r.reason : '—'}`;
  const fellThrough = (counts: Record<GuardReason, number>) =>
    (Object.keys(GUARD_REASON_LABEL) as GuardReason[]).filter((k) => counts[k] > 0)
      .map((k) => `${GUARD_REASON_LABEL[k]} ${counts[k]}`).join(' · ') || 'none';
  const guardActed = (r: GuardRecord) => {
    if (r.acted === true) return `Model acted: ${(r.acted_by ?? []).join(', ')}`;
    if (r.acted === false) return 'Model did nothing';
    return r.observed === false ? 'not observed' : '—';
  };

  const warnCols = [
    { key: 'context', label: 'Context' },
    { key: 'tool', label: 'Tool' },
    { key: 'violation', label: 'Flag' },
    { key: 'mode', label: 'Mode' },
    { key: 'count', label: 'Count' },
  ];
</script>

<header class="view-head">
  <div>
    <h1>Autonomy</h1>
    <p class="subtitle">How Nous's tasks score, where your attention goes, and what it does without asking</p>
  </div>
  <div class="head-right">
    <FilterBar label="Window" required bind:value={days}
      options={[{ value: '7', label: '7 d' }, { value: '30', label: '30 d' }, { value: '90', label: '90 d' }]} />
    <StaleBadge state={pagePoll} />
    <Button variant="outline" size="lg" class="px-4 max-md:min-h-11" onclick={() => void refreshPage()} disabled={pagePoll.loading}>{pagePoll.loading ? 'Loading…' : 'Refresh'}</Button>
  </div>
</header>

{#if $store.data}
  {@const d = $store.data}
  {@const ts = d.task_scores}
  {@const health = scorerHealth(ts.scorer, ts.scorer_version)}
  {@const h = ts.headline}
  {@const w = `${d.window_days} d`}
  {@const acting = d.inventory.tools.filter((t) => t.de_facto_level !== 'L0').length}

  <section class="strip verdict-{health.tone}" aria-labelledby="scorer-title">
    <div>
      <h2 id="scorer-title" class="verdict-title">{health.title}</h2>
      <div class="verdict-detail">{health.detail}</div>
    </div>
    <dl class="strip-meta">
      <div><dt>Scorer version</dt><dd>{ts.scorer_version}</dd></div>
      <div><dt>First score</dt><dd>{fmtWhen(ts.first_scored_at)}</dd></div>
      <div><dt>Latest score write</dt><dd>{fmtWhen(ts.last_scored_at)}</dd></div>
    </dl>
  </section>

  {#if ts.audits_without_action_row > 0}
    <p class="small" role="status">
      {ts.audits_without_action_row} spot-check answer{ts.audits_without_action_row === 1 ? '' : 's'} on file with no matching tap recorded on its card.
    </p>
  {/if}

  <div class="cards">
    <section class="card" aria-labelledby="h-verified">
      <h2 id="h-verified">Done, verified</h2>
      <div class="pair">
        {#each verifiedRows(d) as [label, vs] (label)}
          <div>
            <div class="big">{pct(vs.share)}</div>
            <div class="small muted">{label}: {vs.verified} of {vs.scored} scored subtasks</div>
          </div>
        {/each}
      </div>
      <p class="small muted">A subtask counts when the harness confirmed it or you graded it a success. A score is final 14 days after its task, so Settled reads subtasks that finished {settledSpan(ts.settled_window)}, a window as long as this one that ends 14 days ago.{#if ts.settled_window.held > 0}{' '}{ts.settled_window.held} of them {ts.settled_window.held === 1 ? 'is' : 'are'} not settled, so not counted as settled.{/if}</p>
    </section>
    <section class="card" aria-labelledby="h-overrides">
      <h2 id="h-overrides">Your overrides</h2>
      <div class="big">{h.owner_overrides.total}</div>
      <div class="small muted">{h.owner_overrides.subtasks} on subtasks · {h.owner_overrides.rollups} on DAG runs and intentions</div>
      <p class="small muted">Times you rejected, undid or corrected its work in {w}. On a subtask, each one cancels a verified success; on a DAG run or intention it enters no score.</p>
    </section>
    <section class="card" aria-labelledby="h-penalties">
      <h2 id="h-penalties">Harness penalties</h2>
      <dl class="triple">
        <div><dt>Harness errors</dt><dd>{h.harness_penalties.harness_errors}</dd></div>
        <div><dt>Refusals</dt><dd>{h.harness_penalties.refusals}</dd></div>
        <div><dt>Unverified claims</dt><dd>{h.harness_penalties.unverified_claims}</dd></div>
      </dl>
      <p class="small muted">Over every unit in {w}, DAG runs and intentions included.</p>
    </section>
  </div>

  <section class="panel" aria-labelledby="subtasks-title">
    <div class="panel-head">
      <h2 id="subtasks-title">Subtasks</h2>
      <span class="small muted">
        {#if ts.subtasks.finished == null}
          Coverage is counted from the scorer's first run.
        {:else}
          {coverageFrom(ts.first_scored_at, d.window_days)}: {ts.subtasks.covered} of {ts.subtasks.finished} finished subtasks have a score row ({pct(ts.subtasks.coverage)})
        {/if}
      </span>
    </div>
    <div class="split">
      <div class="breakdown">
        <div class="label">By outcome</div>
        {#each outcomeBars(ts.subtasks.by_outcome) as b (b.key)}
          <div class="bar-row">
            <span class="bar-key">{OUTCOME_LABEL[b.key] ?? b.key}</span>
            <div class="bar"><div class="bar-fill" style:width="{b.pct}%" style:--fill={fill(OUTCOME_TOKEN[b.key])}></div></div>
            <span class="bar-count">{b.count}</span>
          </div>
        {/each}
      </div>
      <div class="table-wrap table-scroll">
      <table class="stats nums">
        <caption class="label">Scores (−1 to 1) · settled: {settledSpan(ts.settled_window)}</caption>
        <thead><tr><th scope="col"></th><th scope="col">Count</th><th scope="col">Mean</th><th scope="col">p10</th><th scope="col">p50</th><th scope="col">p90</th><th scope="col">Overrides</th></tr></thead>
        <tbody>
          {#each statRows(d) as [label, s] (label)}
            <tr>
              <th scope="row">{label}</th><td>{s.count}</td><td>{score(s.mean)}</td><td>{score(s.p10)}</td>
              <td>{score(s.p50)}</td><td>{score(s.p90)}</td><td>{s.overrides}</td>
            </tr>
          {/each}
        </tbody>
      </table>
      </div>
    </div>
  </section>

  {#if $loopStore.data && $loopStore.data.enabled}
    {@const ln = $loopStore.data}
    <section class="panel" aria-labelledby="loop-title">
      <div class="panel-head">
        <h2 id="loop-title">What a finished job costs</h2>
        <span class="small muted">Last {ln.window_days} d · under each number, the {ln.window_days} d before</span>
      </div>
      <div class="table-wrap table-scroll">
        <table class="stats loop">
          <thead>
            <tr>
              <th scope="col"></th>{#each LOOP_COLUMNS as name (name)}<th scope="col">{name}</th>{/each}
            </tr>
          </thead>
          <tbody>
            {#each LOOP_UNITS as [key] (key)}
              {@const now = loopRow(key, ln.current)}
              {@const was = loopRow(key, ln.previous)}
              <tr>
                <th scope="row">{now.label}{#if !now.measured}<div class="small muted">counted by closed steps</div>{/if}</th>
                <td data-label={LOOP_COLUMNS[0]}>{count(now.finished)}<div class="small muted">before: {count(was.finished)}</div></td>
                <td data-label={LOOP_COLUMNS[1]}>
                  {tokens(now.cost)}
                  {#if now.measured}<div class="small muted">output only: {tokens(now.output)}</div>{/if}
                  <div class="small muted">before: {tokens(was.cost)}</div>
                </td>
                <td data-label={LOOP_COLUMNS[2]}>{count(now.unfinished)}<div class="small muted">before: {count(was.unfinished)}</div></td>
                <td data-label={LOOP_COLUMNS[3]}>
                  {#if now.measured}
                    {pct(now.share)}<div class="small muted">before: {pct(was.share)}</div>
                  {:else}
                    <span class="small muted">Not measured</span>
                  {/if}
                </td>
              </tr>
            {/each}
          </tbody>
        </table>
      </div>
      <div class="loop-notes small muted">
        <!-- Without a scorer run the last column is all dashes: say why first. -->
        {#if !ln.scorer_ran}<p>The scorer has not run, so nothing can be counted as checked yet.</p>{/if}
        <p>A dash means there was nothing to count that number from: no finished job, or none with a score yet.</p>
        <p>Tokens leave out input that was read from or saved to the cache, the same way budgets count.</p>
        <p>A job counts as checked only when you graded it, a pull request it opened was merged by someone else, or your spot checks trust its kind of check. No outside check does not mean the job was wrong.</p>
        <p>A goal session's tokens include its tasks and workflows, so the rows overlap. Do not add them.</p>
        {#if ln.current.truncated || ln.previous.truncated}<p>A window held more rows than are read at once, so only its newest are counted.</p>{/if}
      </div>
    </section>
  {/if}

  <!-- F118: the outside judge's numbers, for the page's window; drawn only when the judge is on. -->
  <OutsideJudge {days} refresh={judgeTick} />

  <!-- F118 PR 3: the second judge's settings; drawn only when the server has them on. -->
  <SecondJudge />

  <section class="panel" aria-labelledby="rollups-title">
    <div class="panel-head">
      <h2 id="rollups-title">DAG runs and intentions</h2>
      <span class="small muted">Counted apart: never added into a subtask's score</span>
    </div>
    <div class="table-wrap table-scroll">
      <table class="stats nums">
        <thead>
          <tr>
            <th scope="col"></th><th scope="col">Count</th>
            {#each OUTCOMES as o (o)}<th scope="col">{OUTCOME_LABEL[o]}</th>{/each}
            <th scope="col">Harness errors</th><th scope="col">Refusals</th><th scope="col">Unverified claims</th><th scope="col">Overrides</th>
          </tr>
        </thead>
        <tbody>
          {#each Object.entries(ts.rollups) as [kind, r] (kind)}
            <tr>
              <th scope="row">{ROLLUP_LABEL[kind] ?? kind}</th><td>{r.count}</td>
              {#each OUTCOMES as o (o)}<td>{r.by_outcome[o] ?? 0}</td>{/each}
              <td>{r.own_penalties.harness_errors}</td><td>{r.own_penalties.refusals}</td>
              <td>{r.own_penalties.unverified_claims}</td><td>{r.own_penalties.owner_overrides}</td>
            </tr>
          {/each}
        </tbody>
      </table>
    </div>
  </section>

  {#if d.companion_views}
    {@const views = d.companion_views}
    {@const labels = { page: 'Page', micro_app: 'Micro app', card: 'Use a card instead' }}
    <section class="panel" aria-labelledby="views-title">
      <div class="panel-head">
        <h2 id="views-title">Companion views</h2>
        <span class="small muted">Last 30 days</span>
      </div>
      <dl class="tiles">
        <div><dt>New pages</dt><dd>{views.counts.page ?? 0}</dd></div>
        <div><dt>New micro apps</dt><dd>{views.counts.micro_app ?? 0}</dd></div>
        <div><dt>Use a card instead</dt><dd>{views.counts.card ?? 0}</dd></div>
      </dl>
      {#if views.items.length}
        <details class="reasons">
          <summary>View reasons</summary>
          {#each views.items as item}
            <div>
              <strong>{item.title}</strong>
              <div class="small muted">{labels[item.kind]} · {fmtWhen(item.at)}</div>
              {#if item.reason}<p>{item.reason}</p>{/if}
            </div>
          {/each}
        </details>
      {/if}
    </section>
  {/if}

  <section class="panel" aria-labelledby="attention-title">
    <div class="panel-head">
      <h2 id="attention-title">Your attention</h2>
      <span class="small muted">Last {w}</span>
    </div>
    <dl class="tiles">
      <div><dt>Taps in the companion</dt><dd>{d.taps.total}</dd></div>
      <div><dt>On heartbeat cards</dt><dd>{d.triage_taps.heartbeat}</dd></div>
      <div><dt>On decision cards</dt><dd>{d.triage_taps.decision}</dd></div>
      <div><dt>Approval cards asked</dt><dd>{d.approval_cards_asked}</dd></div>
    </dl>
    <div class="split">
      <div>
        <div class="label">Taps by action</div>
        {#if d.taps.by_action.length === 0}
          <p class="empty">No taps in this window.</p>
        {:else}
          {#each bars(d.taps.by_action.map((a) => [a.action_name, a.count])) as b (b.key)}
            <div class="bar-row">
              <span class="bar-key mono" title={b.key}>{b.key}</span>
              <div class="bar"><div class="bar-fill" style:width="{b.pct}%" style:--fill="var(--series-0)"></div></div>
              <span class="bar-count">{b.count}</span>
            </div>
          {/each}
        {/if}
      </div>
      <div>
        <div class="label">Decision grades</div>
        {#if d.decision_grades.length === 0}
          <p class="empty">No decisions graded in this window.</p>
        {:else}
          <div class="table-wrap table-scroll">
          <table class="stats">
            <thead><tr><th scope="col">Reviewer</th><th scope="col">Outcome</th><th scope="col">Count</th></tr></thead>
            <tbody>
              {#each d.decision_grades as g (`${g.reviewer}|${g.outcome}`)}
                <tr><td class="mono">{g.reviewer}</td><td>{g.outcome ?? '—'}</td><td>{g.count}</td></tr>
              {/each}
            </tbody>
          </table>
          </div>
        {/if}
      </div>
    </div>
  </section>

  <section class="panel" aria-labelledby="inventory-title">
    <div class="panel-head">
      <h2 id="inventory-title">What it did, and who was there</h2>
      <span class="small muted">Last {d.inventory.days} d, whatever the window · side-effecting tools only</span>
    </div>
    {#if d.inventory.tools.length === 0}
      <p class="empty">No side-effecting tool ran in the last {d.inventory.days} days.</p>
    {:else}
      <p class="small">{acting} of {d.inventory.tools.length} tools ran at least once without you in the loop.</p>
      <div class="legend" aria-hidden="true">
        {#each CONTEXTS as k (k)}<span><i style:--fill={fill(CONTEXT_TOKEN[k])}></i>{CONTEXT_LABEL[k]}</span>{/each}
      </div>
      <DataTable columns={toolCols} rows={d.inventory.tools} mode="cards"
        rowKey={(t: InventoryTool) => t.tool_name} rowLabel={(t: InventoryTool) => t.tool_name}>
        {#snippet cell(t: InventoryTool, c: { key: string })}
          {#if c.key === 'tool'}
            <span class="mono">{t.tool_name}</span>
          {:else if c.key === 'runs'}
            <span><strong>{count(t.by_status.success)}</strong>&nbsp;<span class="small muted">of {count(t.total)}</span></span>
          {:else if c.key === 'who'}
            <div class="stack" role="img"
              aria-label={CONTEXTS.map((k) => `${CONTEXT_LABEL[k]} ${t.by_context[k]}`).join(', ')}>
              {#each CONTEXTS as k (k)}
                {#if t.by_context[k] > 0}<div style:width="{share(t, k)}%" style:--fill={fill(CONTEXT_TOKEN[k])}></div>{/if}
              {/each}
            </div>
          {:else if c.key === 'level'}
            {#if successes(t) === 0}
              <span class="small muted">no successful run</span>
            {:else}
              <span class="status-pill" class:status-pill--warn={t.de_facto_level !== 'L0'}>{LEVEL_LABEL[t.de_facto_level] ?? t.de_facto_level}</span>
            {/if}
          {:else if c.key === 'undo'}
            <span class="small" class:muted={!t.compensable}>{t.compensable ? 'yes' : 'no'}</span>
          {/if}
        {/snippet}
        {#snippet detail(t: InventoryTool)}
          <dl class="detail">
            {#each CONTEXTS as k (k)}<div><dt>{CONTEXT_LABEL[k]}</dt><dd>{t.by_context[k]}</dd></div>{/each}
            <div><dt>Failed</dt><dd>{t.by_status.error}</dd></div>
            <div><dt>Refused</dt><dd>{t.by_status.blocked}</dd></div>
            <div><dt>Side effects</dt><dd class="mono">{Object.entries(t.side_effects).map(([k, n]) => `${k} ${n}`).join(' · ') || '—'}</dd></div>
          </dl>
        {/snippet}
      </DataTable>
    {/if}
    <div class="table-scroll">
    <table class="stats censors nums">
      <caption class="label">Censors, last {d.inventory.censors.days} d</caption>
      <thead><tr><th scope="col">Written by</th><th scope="col">Created</th><th scope="col">Deactivated</th></tr></thead>
      <tbody>
        {#each Object.entries(d.inventory.censors.by_provenance) as [p, c] (p)}
          <tr><th scope="row">{p}</th><td>{c.created}</td><td>{c.deactivated}</td></tr>
        {/each}
      </tbody>
    </table>
    </div>
  </section>

  <section class="panel" aria-labelledby="fix-title">
    <div class="panel-head">
      <h2 id="fix-title">Check and fix</h2>
      <span class="small muted">Recurring jobs that kept going wrong · every one so far, whatever the window</span>
    </div>
    {#if !d.job_fixes.enabled}
      <p class="small muted" role="status">Off (<code>NOUS_JOB_FIXES_ENABLED=false</code>): no check starts and no record below moves.</p>
    {/if}
    {#if d.job_fixes.jobs.length === 0}
      {#if d.job_fixes.enabled}
        <p class="empty">No job has needed a check. One starts when 3 of a recurring job's latest 5 scored runs went wrong.</p>
      {/if}
    {:else}
      <DataTable columns={fixCols} rows={d.job_fixes.jobs} mode="cards"
        rowKey={(r: JobFixRow) => r.schedule_id} rowLabel={(r: JobFixRow) => r.job}>
        {#snippet cell(r: JobFixRow, c: { key: string })}
          {#if c.key === 'job'}
            <span class="job" title={r.job}>{r.job}</span>
          {:else if c.key === 'state'}
            {@const s = fixState(r)}
            <span class="status-pill status-pill--{FIX_PILL[s.tone]}">{s.label}</span>
          {:else if c.key === 'why'}
            {@const before = fixBaseline(r)}
            <span class="small">{r.trigger ? FIX_TRIGGER_LABEL[r.trigger] ?? r.trigger : '—'}</span>
            {#if before}<div class="small muted">{before}</div>{/if}
          {:else if c.key === 'outcome'}
            <span class="small">{fixOutcome(r)}</span>
          {:else if c.key === 'when'}
            <span class="small muted">{fmtWhen(fixLatest(r))}</span>
          {/if}
        {/snippet}
        {#snippet detail(r: JobFixRow)}
          <dl class="detail">
            <div><dt>Check started</dt><dd>{fmtWhen(r.started_at)}</dd></div>
            {#if r.applied_at}<div><dt>Change made</dt><dd>{fmtWhen(r.applied_at)}</dd></div>{/if}
            {#if r.settled_at}<div><dt>Settled</dt><dd>{fmtWhen(r.settled_at)}</dd></div>{/if}
            {#if r.stopped_at}<div><dt>Job stopped</dt><dd>{fmtWhen(r.stopped_at)}</dd></div>{/if}
            {#if r.verdict}<div><dt>Verdict of the check</dt><dd>{FIX_VERDICT_LABEL[r.verdict] ?? r.verdict}</dd></div>{/if}
            {#if r.fix_run}<div><dt>Check run</dt><dd class="mono">{r.fix_run}</dd></div>{/if}
            <div><dt>Job id</dt><dd class="mono">{r.schedule_id}{r.active ? '' : ' (stopped)'}</dd></div>
          </dl>
          <!-- Written by the check run: plain text interpolation only, never {@html}. -->
          {#each FIX_TEXTS as [key, label] (key)}
            {#if r.detail[key] && !(key === 'new_instructions' && r.task)}
              {@const shown = key === 'new_instructions' && r.applied_at ? 'Instructions tried, then restored' : label}
              <!-- An applied change that no longer stands was restored by the stop. -->
              <div class="fix-text"><div class="label">{shown}</div><pre>{r.detail[key]}</pre></div>
            {/if}
          {/each}
          {#if r.detail.check}
            {@const ch = r.detail.check}
            <div class="fix-text">
              <div class="label">How the check run ended</div>
              <pre>{[ch.status, ch.outcome].filter(Boolean).join(' / ')}{ch.head ? `: ${ch.head}` : ''}</pre>
            </div>
          {/if}
          {#if r.old_task && r.task}
            <div class="fix-text"><div class="label">Instructions before</div><pre>{r.old_task}</pre></div>
            <div class="fix-text"><div class="label">Instructions now</div><pre>{r.task}</pre></div>
          {/if}
        {/snippet}
      </DataTable>
    {/if}
  </section>

  {@const g = d.guards}
  <section class="panel" aria-labelledby="guard-title">
    <div class="panel-head">
      <h2 id="guard-title">Run guards</h2>
      <span class="small muted">Scheduled jobs and heartbeat checks that run a command before the model · last {w}</span>
    </div>
    {#if !g.enabled}
      <p class="small muted" role="status">Off (<code>NOUS_SCHEDULE_GUARDS_ENABLED=false</code>): every guarded job runs the model as if it had no guard.</p>
    {/if}
    {#if !g.bus_enabled}
      <p class="small muted" role="status">Only the skips of scheduled jobs are recorded: the event bus is off (<code>NOUS_EVENT_BUS_ENABLED=false</code>), so the other counts, and every heartbeat check count, read 0.</p>
    {/if}
    {#if g.shadow_misses > 0}
      <div class="strip verdict-bad" role="alert">
        <div>
          <div class="verdict-title">{g.shadow_misses} shadow miss{g.shadow_misses === 1 ? '' : 'es'}</div>
          <div class="verdict-detail">
            Runs the guard would have skipped in which the model still acted
            ({GUARD_ACTING.filter((k) => g.shadow_misses_by_signal[k] > 0).map((k) => `${k} ${g.shadow_misses_by_signal[k]}`).join(', ')}).
            In skip mode that work would not have happened.
          </div>
        </div>
      </div>
    {/if}
    {#if g.schedules.length === 0 && !g.other && g.checks.length === 0}
      <p class="empty">No schedule or heartbeat check has a guard. A guard is set by hand in the row's metadata; see F107.</p>
    {:else if g.schedules.length === 0 && !g.other}
      <p class="small muted">No schedule has a guard.</p>
    {:else}
      <div class="table-wrap table-scroll">
        <table class="stats guards">
          <thead><tr><th scope="col">Job</th><th scope="col">Guard</th><th scope="col">Mode</th><th scope="col">Runs</th><th scope="col">Skipped</th><th scope="col">Would skip</th><th scope="col">Shadow misses</th></tr></thead>
          <tbody>
            {#each g.schedules as s (s.schedule_id)}
              <tr>
                <th scope="row"><span class="job" title={s.job}>{s.job}</span></th>
                <td><span class="mono">{s.name ?? '—'}</span>{#if !s.allowlisted}{' '}<span class="status-pill status-pill--warn">not allowlisted</span>{/if}</td>
                <td><span class="status-pill" class:status-pill--warn={s.mode !== 'shadow' && s.mode !== 'skip'}>{guardMode(s.mode)}</span></td>
                <td>{s.runs}</td>
                <td>{s.skipped}</td>
                <td>{s.would_skip}</td>
                <td class:acted={s.shadow_misses > 0} data-testid="schedule-misses">{s.shadow_misses}</td>
              </tr>
              {@render lastRuns(s.last_runs, 'of this job')}
            {/each}
            {#if g.other}
              <tr class="other">
                <th scope="row">Other (stopped, de-guarded or unresolved)</th>
                <td>—</td>
                <td>—</td>
                <td>{g.other.runs}</td>
                <td>{g.other.skipped}</td>
                <td>{g.other.would_skip}</td>
                <td class:acted={g.other.shadow_misses > 0} data-testid="schedule-misses">{g.other.shadow_misses}</td>
              </tr>
              {@render lastRuns(g.other.last_runs, 'in no row above')}
            {/if}
          </tbody>
        </table>
      </div>
    {/if}
    {#if g.checks.length > 0}
      <div class="table-wrap table-scroll">
        <table class="stats guards" data-testid="guard-checks">
          <thead><tr><th scope="col">Heartbeat check</th><th scope="col">Guard</th><th scope="col">Mode</th><th scope="col">Runs</th><th scope="col">Skipped</th><th scope="col">Would skip</th><th scope="col">Shadow misses</th></tr></thead>
          <tbody>
            {#each g.checks as c (c.check_id)}
              <tr>
                <th scope="row"><span class="mono">{c.check ?? c.check_id}</span>{#if c.enabled === false}{' '}<span class="status-pill">disabled</span>{/if}</th>
                <td>
                  {#if c.mode === null}<span class="small muted">guard removed</span>
                  {:else}<span class="mono">{c.name ?? '—'}</span>{#if !c.allowlisted}{' '}<span class="status-pill status-pill--warn">not allowlisted</span>{/if}{/if}
                </td>
                <td>{#if c.mode !== null}<span class="status-pill" class:status-pill--warn={c.mode !== 'shadow' && c.mode !== 'skip'}>{guardMode(c.mode)}</span>{:else}—{/if}</td>
                <td>{c.runs}</td>
                <td>{c.skipped}</td>
                <td>{c.would_skip}</td>
                <td class:acted={c.shadow_misses > 0} data-testid="check-misses">{c.shadow_misses}</td>
              </tr>
              {@render lastRuns(c.last_runs, 'of this check')}
            {/each}
          </tbody>
        </table>
      </div>
    {/if}
    <dl class="tiles guard-tiles">
      <div><dt>Runs</dt><dd>{g.runs}</dd></div>
      <div><dt>Guard ran</dt><dd>{g.guard_runs}</dd></div>
      <div><dt>Skipped</dt><dd>{g.skipped}</dd></div>
      <div><dt>Would have skipped</dt><dd>{g.would_skip}</dd></div>
    </dl>
    <p class="small">Fell through to the model: {fellThrough(g.fell_through)}</p>
    {#if g.would_skip_unrecorded > 0}
      <p class="small muted">{g.would_skip_unrecorded} would-skip run{g.would_skip_unrecorded === 1 ? ' has' : 's have'} no record of what the model did (still running, or the record was lost), so {g.would_skip_unrecorded === 1 ? 'it is' : 'they are'} not in the shadow-miss count.</p>
    {/if}
    {#if g.would_skip_unobserved > 0}
      <p class="small muted">{g.would_skip_unobserved} would-skip run{g.would_skip_unobserved === 1 ? ' was' : 's were'} not observed: no structured report (the legacy path, or a turn that ended without one), so a finding could not be seen and {g.would_skip_unobserved === 1 ? 'it is' : 'they are'} neither a shadow miss nor clean.</p>
    {/if}
    {#snippet lastRuns(rows: GuardRecord[], of: string)}
      {#if rows.length > 0}
        <tr class="last-runs">
          <td colspan="7">
            <details>
              <summary class="small">Last {rows.length} run{rows.length === 1 ? '' : 's'} {of}</summary>
              {@render guardRecords(rows)}
            </details>
          </td>
        </tr>
      {/if}
    {/snippet}
    {#snippet guardRecords(rows: GuardRecord[], caption?: string)}
      <div class="table-wrap table-scroll">
        <!-- Command output and job text: plain text interpolation only, never {@html}. -->
        <table class="stats guards">
          {#if caption}<caption class="label">{caption}</caption>{/if}
          <thead><tr><th scope="col">When</th><th scope="col">Guard</th><th scope="col">Result</th><th scope="col">Exit</th><th scope="col">After the turn</th><th scope="col">stderr</th></tr></thead>
          <tbody>
            {#each rows as r, i (`${r.at}-${r.subtask_id ?? r.check_id}-${i}`)}
              <tr>
                <td>{fmtWhen(r.at)}</td>
                <td><span class="mono">{r.name ?? '—'}</span> <span class="small muted">{recordMode(r)}</span></td>
                <td>{guardOutcome(r)}</td>
                <td>{r.timed_out ? 'timed out' : (r.exit_code ?? '—')}{#if r.duration_ms !== null}{' '}<span class="small muted">{r.duration_ms} ms</span>{/if}</td>
                <td class:acted={r.acted === true}>{guardActed(r)}</td>
                <td class="wrap">{#if r.stderr_head}<pre>{r.stderr_head}</pre>{:else}—{/if}</td>
              </tr>
            {/each}
          </tbody>
        </table>
      </div>
    {/snippet}
    {#if g.recent.length > 0}
      {@render guardRecords(g.recent, `Latest ${g.recent.length} records`)}
    {/if}
  </section>

  <section class="panel" aria-labelledby="warn-title">
    <div class="panel-head">
      <h2 id="warn-title">Tool-policy flags</h2>
      <span class="small muted">Last {w} · top 50 by count · details in Harness</span>
    </div>
    <!-- Gate on the flag, never on the list: with persistence off the server sends [] for "not recorded". -->
    {#if !d.events_persisted}
      <p class="empty">Not measured — event persistence is off (<code>NOUS_F026_PERSISTENCE_ENABLED=false</code>).</p>
    {:else if d.warn_classes.length === 0}
      <p class="empty">Nothing flagged in this window.</p>
    {:else}
      <div class="table-wrap table-scroll">
      <DataTable columns={warnCols} rows={d.warn_classes}
        rowKey={(r: AutonomyData['warn_classes'][number]) => JSON.stringify([r.mode, r.context_kind, r.violation, r.tool_name])}>
        {#snippet cell(r: AutonomyData['warn_classes'][number], c: { key: string })}
          {#if c.key === 'context'}
            <span class="small">{r.context_kind}</span>
          {:else if c.key === 'tool'}
            <span class="mono">{r.tool_name}</span>
          {:else if c.key === 'violation'}
            <span class="mono" title={FLAG_GLOSS[r.violation] ?? ''}>{r.violation}</span>
          {:else if c.key === 'mode'}
            <span class="small muted">{r.mode}</span>
          {:else if c.key === 'count'}
            <strong>{r.count}</strong>
          {/if}
        {/snippet}
      </DataTable>
      </div>
    {/if}
  </section>
{:else if $store.error}
  <p class="state-msg error">Failed to load autonomy data — retrying…</p>
{:else}
  <p class="state-msg">Loading…</p>
{/if}

<style>
  .view-head { display: flex; align-items: flex-start; justify-content: space-between; gap: 1rem; flex-wrap: wrap; margin-bottom: 1.25rem; }
  .head-right { display: flex; align-items: center; gap: 0.75rem; flex-wrap: wrap; }
  h1 { font-size: 30px; font-weight: 650; margin: 0 0 0.25rem; letter-spacing: -0.022em; line-height: 1.15; }
  h2 { font-size: 0.9375rem; font-weight: 600; margin: 0; }
  .subtitle { font-size: 0.8125rem; color: var(--muted); margin: 0; }
  .strip { display: flex; justify-content: space-between; align-items: center; gap: 1rem 2rem; flex-wrap: wrap;
    padding: 0.875rem 1.125rem; border-radius: var(--card-radius); border: 1px solid; margin-bottom: 1rem; }
  /* Status by token: the alphas of the old literals are the mix percentages (dark identical). */
  .verdict-warn { color: var(--warn-text); border-color: color-mix(in srgb, var(--warn-text) 35%, transparent);
    background: color-mix(in srgb, var(--warn-text) 8%, transparent); }
  .verdict-ok { color: var(--ok-text); border-color: color-mix(in srgb, var(--ok-text) 35%, transparent);
    background: color-mix(in srgb, var(--ok-text) 8%, transparent); }
  .verdict-bad { color: var(--err-text); border-color: color-mix(in srgb, var(--tone-bad) 50%, transparent);
    background: color-mix(in srgb, var(--tone-bad) 10%, transparent); margin: 0 0 1rem; }
  .verdict-bad .verdict-title { font-size: 1rem; }
  .verdict-muted { color: var(--muted); border-color: var(--border); background: transparent; }
  .verdict-title { font-size: 0.875rem; font-weight: 700; }
  .verdict-detail { font-size: 0.8125rem; color: var(--text); margin-top: 0.125rem; }
  .strip-meta { display: flex; gap: 1.5rem; flex-wrap: wrap; margin: 0; }
  .strip-meta dt, .tiles dt, .triple dt, .detail dt, .label { font-size: 0.6875rem; font-weight: 600; color: var(--muted);
    text-transform: none; letter-spacing: 0; }
  .strip-meta dd { margin: 0.125rem 0 0; font-size: 0.8125rem; color: var(--text); }
  .cards { display: grid; grid-template-columns: repeat(auto-fit, minmax(min(260px, 100%), 1fr)); gap: 1rem; }
  .card, .panel { background: var(--surface); border: var(--card-border); border-radius: var(--card-radius); box-shadow: var(--card-shadow);
    padding: 1.25rem; min-width: 0; }
  .card { display: flex; flex-direction: column; gap: 0.75rem; }
  .card p { margin: 0; }
  .panel { margin-top: 1.25rem; }
  .panel-head { display: flex; align-items: baseline; justify-content: space-between; gap: 0.5rem 1rem; flex-wrap: wrap; margin-bottom: 0.875rem; }
  .pair { display: grid; grid-template-columns: 1fr 1fr; gap: 1rem; }
  .big { font-size: 2rem; font-weight: 700; line-height: 1.1; }
  .triple { display: grid; grid-template-columns: repeat(3, minmax(0, 1fr)); gap: 0.75rem; margin: 0; }
  .triple dd, .tiles dd { margin: 0.125rem 0 0; font-size: 1.5rem; font-weight: 700; }
  .reasons summary { cursor: pointer; font-size: 0.875rem; font-weight: 600; }
  .reasons > div { margin-top: 0.75rem; padding-top: 0.75rem; border-top: 1px solid var(--border);
    font-size: 0.875rem; overflow-wrap: anywhere; }
  .reasons p { margin-top: 0.25rem; }
  .tiles { display: grid; grid-template-columns: repeat(auto-fit, minmax(150px, 1fr)); gap: 0.75rem; margin: 0 0 1rem; }
  .split > * { min-width: 0; }
  .split { display: grid; grid-template-columns: repeat(auto-fit, minmax(min(300px, 100%), 1fr)); gap: 1.25rem 2rem; align-items: start; }
  .breakdown { display: flex; flex-direction: column; gap: 0.5rem; }
  .bar-row { display: grid; grid-template-columns: minmax(0, 10rem) minmax(0, 1fr) 2.75rem; gap: 0.625rem; align-items: center; margin-top: 0.375rem; }
  .bar-key { font-size: 0.8125rem; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
  .bar { height: 8px; border-radius: 4px; background: var(--border); overflow: hidden; }
  .bar-fill { height: 100%; border-radius: 4px; background: var(--fill); }
  .bar-count { font-size: 0.8125rem; font-weight: 600; text-align: right; }
  /* contain: a wide table scrolls in its own box instead of widening the page (main is a flex item). */
  .table-wrap { overflow-x: auto; contain: inline-size; }
  .stats { width: 100%; border-collapse: collapse; font-size: 0.8125rem; }
  .stats caption { text-align: left; padding-bottom: 0.375rem; }
  .stats th, .stats td { padding: 0.375rem 0.5rem; text-align: right; border-bottom: 1px solid var(--border); white-space: nowrap; }
  .stats th:first-child, .stats td:first-child { text-align: left; }
  /* The dense table (the prototype's): a 12px header, numbers in the narrow width. */
  .stats thead th { font-size: 12px; font-weight: 600; color: var(--muted); }
  /* Only the all-number tables (.nums): the run-guard and grade tables hold words and pills. */
  .nums td:not(:first-child) { font-stretch: 85%; }
  .censors { margin-top: 1.25rem; max-width: 28rem; }
  .loop td .small { margin-top: 0.125rem; }
  .loop-notes { margin-top: 0.75rem; }
  .loop-notes p { margin: 0.25rem 0 0; }
  .guards { margin-bottom: 1rem; }
  .guards td.wrap { white-space: normal; text-align: left; min-width: 12rem; }
  .guards td.wrap pre { margin: 0; font-family: var(--font-mono); font-size: 0.75rem; white-space: pre-wrap; overflow-wrap: anywhere;
    max-height: 8rem; overflow-y: auto; }
  .guards td.acted { color: var(--st-partial); font-weight: 600; }
  .guard-tiles { margin-top: 0.25rem; }
  .guards tr.last-runs > td { text-align: left; white-space: normal; }
  .guards tr.last-runs .guards { margin: 0.25rem 0 0.5rem; }
  .legend { display: flex; gap: 1rem; flex-wrap: wrap; font-size: 0.75rem; color: var(--muted); margin: 0.5rem 0 0.75rem; }
  .legend i { display: inline-block; width: 0.625rem; height: 0.625rem; border-radius: 2px; margin-right: 0.375rem; vertical-align: -1px;
    background: var(--fill); }
  .stack { display: flex; width: 8rem; max-width: 100%; height: 8px; border-radius: 4px; background: var(--border); overflow: hidden; }
  .stack > div { background: var(--fill); }
  /* The states and levels are app.css's .status-pill (one tinted pill on every screen). */
  /* Two lines at most. It wraps anywhere, because an unbreakable line would widen the page on a phone (min-content). */
  .job { display: -webkit-box; -webkit-box-orient: vertical; -webkit-line-clamp: 2; line-clamp: 2; overflow: hidden;
    overflow-wrap: anywhere; max-width: 28rem; font-size: 0.8125rem; }
  .fix-text { margin-top: 0.5rem; min-width: 0; }
  .fix-text pre { margin: 0.25rem 0 0; font-family: var(--font-mono); font-size: 0.75rem; white-space: pre-wrap;
    overflow-wrap: anywhere; max-height: 16rem; overflow-y: auto; }
  .detail { display: grid; grid-template-columns: repeat(auto-fill, minmax(160px, 1fr)); gap: 0.5rem 1.5rem; margin: 0; padding: 0.5rem 0; }
  .detail dd { margin: 0.125rem 0 0; font-size: 0.8125rem; overflow-wrap: anywhere; }
  .mono, code { font-family: var(--font-mono); font-size: 0.75rem; }
  .empty { color: var(--muted); font-size: 0.875rem; text-align: center; padding: 1rem 0; margin: 0; }
  .small { font-size: 0.75rem; }
  .muted { color: var(--muted); }
  .state-msg { margin-top: 2rem; text-align: center; color: var(--muted); font-size: 0.875rem; }
  .state-msg.error { color: var(--err-text); }
  @media (max-width: 520px) {
    .triple { grid-template-columns: 1fr 1fr; }
    .bar-row { grid-template-columns: minmax(0, 7rem) minmax(0, 1fr) 2.5rem; }
  }
  /* What a finished job costs, on a phone: each row a small stacked block, its name, then each number beside its
     column's name (data-label), so nothing scrolls sideways. The numbers of a cell stack at the right. */
  @media (max-width: 640px) {
    .loop thead { display: none; }
    .loop tbody { display: block; }
    .loop tbody tr { display: block; padding: 0.5rem 0; border-bottom: 1px solid var(--border); }
    .loop tbody th { display: block; position: static; padding: 0 0 0.25rem; border: 0; white-space: normal; }
    .loop tbody td { display: grid; grid-template-columns: minmax(0, 1fr) auto; column-gap: 0.75rem; position: static;
      padding: 0.125rem 0; border: 0; white-space: normal; }
    .loop tbody td::before { content: attr(data-label); grid-column: 1; grid-row: 1 / span 3; text-align: left; color: var(--muted); }
    .loop tbody td > * { grid-column: 2; }
  }
</style>
