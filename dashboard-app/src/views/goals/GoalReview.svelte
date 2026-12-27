<script lang="ts">
  import { tick } from 'svelte';
  import { Button } from '../../lib/ui/button';
  import {
    CHECK_RESULT_WORDS, HELD_REASON_WORDS, PILL, RESTART_CONFIRM_LABEL, RESTART_LABEL, RESTART_OFF_TEXT, RESTART_TEXT, REVIEW_CHECKS_TITLE, REVIEW_FINDINGS_TITLE,
    REVIEW_OFF_TEXT, REVIEW_ON_TEXT, REVIEW_TITLE, REVIEW_UNTRUSTED_TEXT, cycleLine, phaseWords, refusalText,
    restartFixing, restartedText, shownOfText, type GoalReview, type ReviewCycle,
  } from '../../lib/goals';

  // The review of a team's work before its goal is marked done (GET /goals/{ref} `review`): where the cycle stands,
  // why it is held, and what the reviewer found and checked. The reviewer's text is untrusted: every piece is a text
  // node, bounded by the server. Restart fixing is offered only where the server says it can be (`can_restart`) and
  // asks first: the first click keeps the goal, cycle and version shown, and the question is withdrawn as soon as any
  // of them changes or the cycle stops being restartable, so Yes sends only what the owner saw. The pane shows this
  // block only for a goal with a cycle.
  let { ref, review, cycle, onChanged, staysPaused = false }: {
    ref: string; review: GoalReview; cycle: ReviewCycle; staysPaused?: boolean; onChanged: () => Promise<void>;
  } = $props();

  let word = $derived(phaseWords(cycle));
  let topUp = $derived(review.enabled && cycle.held_reason === 'no_capacity' ? cycle.required_total ?? undefined : undefined);
  type Shown = { ref: string; n: number; version: number; required_total?: number };
  let asked = $state<Shown | null>(null);
  let busy = $state(false);
  let result = $state<{ text: string; ok: boolean } | null>(null);
  const stillShown = (a: Shown) => a.ref === ref && a.n === cycle.n && a.version === cycle.version && a.required_total === topUp && (cycle.can_restart || !!topUp);
  // The question as it stands: none the moment what was asked about is no longer what is shown.
  let confirming = $derived(asked !== null && stillShown(asked) ? asked : null);
  $effect(() => {
    if (asked !== null && !stillShown(asked)) asked = null;
  });

  async function restart() {
    const sent = confirming;
    if (busy || sent === null) return;
    busy = true;
    result = null;
    try {
      const answer = await restartFixing(sent.ref, sent);
      result = { text: sent.required_total ? (staysPaused ? 'Total raised. The goal stays paused.' : 'Total raised. The review continues next session.') : staysPaused ? `Cycle ${answer.n} started. The goal stays paused.` : restartedText(answer.n), ok: true };
    } catch (err) {
      result = { text: refusalText(err), ok: false };
    }
    asked = null;
    busy = false;
    await onChanged();
    await tick();
    document.getElementById(`goal-v.${ref}.result`)?.focus();
  }
</script>

<div class="card" data-section="goal-review">
  <h3>{REVIEW_TITLE}</h3>
  {#if review.enabled}<p class="line">{REVIEW_ON_TEXT}</p>{:else}<p class="line warn">{REVIEW_OFF_TEXT}</p>{/if}
  <div class="state">
    <span class="status-pill {PILL[word.tone]}">{word.text}</span>
    <span class="line">{cycleLine(cycle)}</span>
  </div>
  {#if cycle.phase === 'held' && cycle.held_reason && HELD_REASON_WORDS[cycle.held_reason]}
    <p class="held">{HELD_REASON_WORDS[cycle.held_reason]}</p>
  {/if}
  {#if cycle.phase === 'held' && cycle.held_why}<p class="line">{cycle.held_why}</p>{/if}

  {#if cycle.phase === 'held'}
    <p class="line">Answering a question does not restart this review.</p>
  {/if}
  {#if cycle.can_restart || topUp}
    {#if topUp}
      <p class="line">Raise the total to {topUp.toLocaleString()} tokens. The daily limit stays the same.</p>
    {:else if staysPaused}
      <p class="line">Restarting carries the findings into a new cycle. The goal stays paused until you resume it.</p>
    {:else}
      <p class="line">{review.enabled ? RESTART_TEXT : RESTART_OFF_TEXT}</p>
    {/if}
    <div class="actions">
      {#if confirming}
        <Button size="sm" class="max-md:min-h-11 max-md:px-4" disabled={busy} onclick={() => void restart()}>
          {busy ? 'Working…' : topUp ? 'Yes, raise the total' : RESTART_CONFIRM_LABEL}
        </Button>
        <Button variant="outline" size="sm" class="max-md:min-h-11 max-md:px-4" disabled={busy} onclick={() => { asked = null; }}>Cancel</Button>
      {:else}
        <Button variant="outline" size="sm" class="max-md:min-h-11 max-md:px-4" aria-expanded={false} onclick={() => { asked = { ref, n: cycle.n, version: cycle.version, required_total: topUp }; result = null; }}>
          {topUp ? `Raise total to ${topUp.toLocaleString()}` : RESTART_LABEL}
        </Button>
      {/if}
    </div>
  {/if}
  {#if result}
    <p class="note" class:note-err={!result.ok} id="goal-v.{ref}.result" tabindex="-1" role={result.ok ? 'status' : 'alert'}>{result.text}</p>
  {/if}

  {#if cycle.findings.length}
    <h4>{REVIEW_FINDINGS_TITLE}</h4>
    <p class="line">{REVIEW_UNTRUSTED_TEXT}</p>
    <ul class="findings">
      {#each cycle.findings as finding, i (i)}<li>{finding}</li>{/each}
    </ul>
    {#if shownOfText(cycle.findings.length, cycle.findings_total)}<p class="line">{shownOfText(cycle.findings.length, cycle.findings_total)}</p>{/if}
  {/if}

  {#if cycle.notes?.length}
    <h4>Notes</h4>
    <p class="line">{REVIEW_UNTRUSTED_TEXT}</p>
    <ul class="findings">
      {#each cycle.notes as note, i (i)}<li>{note}</li>{/each}
    </ul>
    {#if cycle.notes_total && cycle.notes_total > cycle.notes.length}
      <p class="line">{shownOfText(cycle.notes.length, cycle.notes_total)}</p>
    {/if}
  {/if}

  {#if cycle.checks.length}
    <h4>{REVIEW_CHECKS_TITLE}</h4>
    <ul class="checks">
      {#each cycle.checks as check, i (i)}
        <li>
          <span class="check-id">{check.id}</span>
          <span class="result result-{check.result}">{CHECK_RESULT_WORDS[check.result] ?? check.result}</span>
          {#if check.refs.length}<span class="refs">Evidence: {check.refs.join(', ')}</span>{/if}
        </li>
      {/each}
    </ul>
    {#if shownOfText(cycle.checks.length, cycle.checks_total)}<p class="line">{shownOfText(cycle.checks.length, cycle.checks_total)}</p>{/if}
  {/if}
</div>

<style>
  .card { background: var(--surface); border: var(--card-border); border-radius: var(--card-radius); box-shadow: var(--card-shadow);
    padding: 1.125rem 1.25rem; margin-bottom: 1.25rem; min-width: 0; }
  h3 { font-size: 0.9375rem; font-weight: 650; margin: 0 0 0.5rem; }
  h4 { font-size: 0.8125rem; font-weight: 650; margin: 1rem 0 0.25rem; }
  .line { font-size: 0.75rem; line-height: 1.4; color: var(--muted); margin: 0.125rem 0 0; max-width: 80ch; overflow-wrap: anywhere; }
  .warn { color: var(--warn-text); }
  .state { display: flex; align-items: center; gap: 0.375rem 0.5rem; flex-wrap: wrap; margin-top: 0.625rem; }
  .state .line { margin: 0; }
  .held { font-size: 0.8125rem; font-weight: 600; margin: 0.375rem 0 0; }
  .findings { list-style: disc; margin: 0.375rem 0 0; padding-left: 1.25rem; font-size: 0.8125rem; line-height: 1.45; max-width: 80ch; }
  .findings li { overflow-wrap: anywhere; white-space: pre-wrap; margin-top: 0.25rem; }
  .checks { list-style: none; margin: 0.25rem 0 0; padding: 0; }
  .checks li { display: flex; flex-wrap: wrap; align-items: baseline; gap: 0.25rem 0.75rem; padding: 0.375rem 0;
    border-top: 1px solid var(--border); font-size: 0.8125rem; min-width: 0; }
  .checks li:first-child { border-top: 0; }
  .check-id, .refs { font-family: var(--font-mono); font-size: 0.75rem; overflow-wrap: anywhere; min-width: 0; }
  .refs { color: var(--muted); flex-basis: 100%; }
  .result { font-weight: 600; }
  .result-fail { color: var(--warn-text); }
  .result-not_run { color: var(--muted); }
  .actions { display: flex; gap: 0.5rem; flex-wrap: wrap; align-items: center; margin-top: 0.625rem; }
  .note { font-size: 0.75rem; color: var(--save-ok); margin: 0.375rem 0 0; overflow-wrap: anywhere; }
  .note-err { color: var(--warn-text); }
  .note:focus { outline: 2px solid var(--focus-ring); outline-offset: 2px; border-radius: var(--radius-sm); }
</style>
