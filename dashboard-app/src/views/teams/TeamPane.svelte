<script lang="ts">
  import { tick } from 'svelte';
  import { Button } from '../../lib/ui/button';
  import { routeHref } from '../../lib/router';
  import GoalAsks from '../goals/GoalAsks.svelte';
  import TeamTimeline from './TeamTimeline.svelte';
  import TeamTasks from './TeamTasks.svelte';
  import TeamMessages from './TeamMessages.svelte';
  import TeamMembers from './TeamMembers.svelte';
  import {
    ACTION_TEXT, BUDGET_UNCHANGED_TEXT, PENDING_TEXT, asksFirst, budgetProblem, confirmText, formatNumber, goalAction,
    heldText, refusalText, resumeLabel, spentPercent, typedNumber,
    type Action, type GoalDetail, type GoalOptions,
  } from '../../lib/goals';
  import {
    ADD_BUDGET_LABEL, ASKS_TITLE, CHECK_REFUSES_TEXT, GOAL_OF_TEAM_LABEL, MESSAGE_HINT, MESSAGE_LABEL, MESSAGE_SENT,
    NOT_STARTED_TEXT, NO_LABEL, NO_TASKS_ENDED_TEXT, NO_TASKS_TEXT, PAUSE_NOTE, TEAM_SETTINGS_LABEL,
    WHOLE_GOAL_NOTE, YES_LABEL, asideText, budgetNote, endedText, factsOf, offText, sessionLabel, statusSentence,
    type TeamAnswer,
  } from '../../lib/teams';

  // One team: what it does in a sentence, the owner's actions on its goal (the ones the server offers now), its
  // numbers, what the coordinator asks (GoalAsks, as on the Goals screen), then how the team is working, its tasks, the
  // log and the members. An action that spends or ends something says so and waits for a Yes; a message to the
  // coordinator is a note on the goal. Ids are `team-<letter>.<ref>[.<part>]`.
  let {
    goal,
    answer,
    options,
    now,
    reading = null,
    onChanged,
  }: {
    goal: GoalDetail;
    answer: TeamAnswer;
    options: GoalOptions;
    now: number;
    /** Said beside the picker while another session than the one shown is read, or could not be. */
    reading?: string | null;
    onChanged: () => Promise<void>;
  } = $props();

  type Note = { text: string; ok: boolean };
  type Open = 'note' | Action | null;
  const ACTIONS: Action[] = ['approve', 'resume', 'budget', 'pause', 'stop'];
  let buttons = $derived(ACTIONS.filter((a) => goal.actions.includes(a)));
  let canWrite = $derived(goal.actions.includes('note'));
  let open = $state<Open>(null);
  let busy = $state<Action | null>(null);
  let said = $state<Note | null>(null);
  let text = $state('');
  let total = $state('');
  let day = $state('');

  let session = $derived(answer.session);
  let facts = $derived(factsOf(answer.tasks));
  let sentence = $derived(statusSentence(answer, goal));
  let live = $derived(session !== null && session.ended_at === null);
  let driverRunning = $derived(options.driver_running === true);
  let startedOf = $derived(new Map(goal.sessions.map((s) => [s.n, s.started_at])));
  let newTotal = $derived(typedNumber(total));
  let newDay = $derived(typedNumber(day));
  let budgetWrong = $derived(budgetProblem(newTotal, newDay, goal, options));
  /** The line that is selected in the picture and in the log, by its id; and how many of the lines are shown. */
  let selected = $state<number | null>(null);
  let step = $state<number | null>(null);
  // Another session: nothing of it is chosen yet.
  let lastSession: number | null = null;
  $effect(() => {
    const n = answer.session?.n ?? null;
    if (n === lastSession) return;
    lastSession = n;
    selected = null;
    step = null;
  });

  const label = (action: Action) =>
    action === 'budget' ? ADD_BUDGET_LABEL : action === 'resume' ? resumeLabel(goal) : ACTION_TEXT[action].label;
  const id = (part: string) => `team-a.${goal.ref}.${part}`;
  const byId = (part: string) => document.getElementById(id(part));

  async function press(which: 'note' | Action) {
    if (busy) return;
    if (open === which) return close();
    said = null;
    if (which === 'budget') {
      total = String(goal.total_budget);
      day = String(goal.day_budget);
    }
    if (which !== 'note' && !asksFirst(which)) {
      open = null;
      return run(which);
    }
    open = which;
    await tick();
    byId(which === 'note' ? 'text' : which === 'budget' ? 'total' : 'says')?.focus();
  }

  async function close() {
    const was = open;
    open = null;
    await tick();
    if (was) byId(was)?.focus();
  }

  async function run(action: Action, body?: object) {
    if (busy) return;
    busy = action;
    let outcome: Note;
    try {
      await goalAction(goal.ref, action, body);
      outcome = { text: action === 'note' ? MESSAGE_SENT : action === 'pause' ? PAUSE_NOTE : ACTION_TEXT[action].done, ok: true };
      if (action === 'note') text = '';
      open = null;
    } catch (err) {
      outcome = { text: refusalText(err), ok: false };
    }
    await onChanged();
    busy = null;
    said = outcome;
    await tick();
    if (outcome.ok) (byId(action) ?? document.getElementById(`team-h.${goal.ref}`))?.focus();
  }

  function yes(action: Action) {
    if (action !== 'budget') return run(action);
    const body: { total?: number; day?: number } = {};
    if (newTotal !== goal.total_budget) body.total = newTotal;
    if (newDay !== goal.day_budget) body.day = newDay;
    return run('budget', body);
  }

  function pickSession(e: Event) {
    const n = Number((e.currentTarget as HTMLSelectElement).value);
    const newest = answer.open_session ?? answer.sessions[answer.sessions.length - 1];
    location.hash = routeHref('teams', [goal.ref], n === newest ? undefined : { session: String(n) });
  }
</script>

<svelte:window onkeydown={(e) => {
  if (e.key === 'Escape' && open && busy === null) void close();
}} />

<section class="card" aria-labelledby="team-h.{goal.ref}">
  <div class="head">
    <div class="title">
      <h2 id="team-h.{goal.ref}" tabindex="-1">{goal.title}</h2>
      <span class="ref">{goal.ref}</span>
    </div>
    <a class="link" href={routeHref('goals', ['g', goal.ref])}>{GOAL_OF_TEAM_LABEL}</a>
  </div>
  <p class="say"><b class:waits={sentence.lead.startsWith('Waiting for you')}>{sentence.lead}.</b>{#if sentence.rest}{' '}{sentence.rest}{sentence.waiting ? ', ' : '.'}{/if}{#if sentence.waiting}{#if !sentence.rest}{' '}{/if}<span class="waits">{sentence.waiting}.</span>{/if}</p>

  {#if answer.sessions.length > 1 || session?.ended_at}
    <div class="which">
      {#if answer.sessions.length > 1}
        <label for="team-s.{goal.ref}">Session</label>
        <select id="team-s.{goal.ref}" value={session?.n} onchange={pickSession}>
          {#each [...answer.sessions].reverse() as n (n)}
            <option value={n}>{sessionLabel(n, startedOf.get(n) ?? (n === session?.n ? session.started_at : null))}</option>
          {/each}
        </select>
      {/if}
      {#if reading}<span class="hint" role="status">{reading}</span>{:else if session?.ended_at}<span class="hint">{endedText(session.ended_at)}</span>{/if}
    </div>
  {/if}

  {#if answer.off && live}
    <p class="reason">{offText(answer.off)}</p>
  {:else if answer.held}
    <p class="reason">{heldText(answer.held)}.{#if answer.off}{' '}<a href={routeHref('limits', 'team')}>{TEAM_SETTINGS_LABEL}</a>{/if}</p>
  {/if}
  {#if answer.check === 'refuse' && goal.state === 'active' && !answer.off}
    <p class="reason">{CHECK_REFUSES_TEXT} See <a href={routeHref('limits', 'team')}>{TEAM_SETTINGS_LABEL}</a>.</p>
  {/if}
  {#if goal.pause_sentence}<p class="reason">{goal.pause_sentence}</p>{/if}
  {#if goal.state === 'paused' && live}<p class="hint">{PAUSE_NOTE}</p>{/if}
  {#if goal.pending_request}<p class="hint">{PENDING_TEXT[goal.pending_request]}</p>{/if}

  {#if buttons.length || canWrite}
    <div class="actions">
      {#if canWrite}
        <Button id={id('note')} size="sm" variant="outline" class="max-md:min-h-11 max-md:px-4" disabled={busy !== null}
          aria-expanded={open === 'note'} onclick={() => void press('note')}>{MESSAGE_LABEL}</Button>
      {/if}
      {#each buttons as action (action)}
        <Button id={id(action)} data-action={action} size="sm" variant={action === 'approve' || action === 'resume' ? 'default' : 'outline'}
          class="max-md:min-h-11 max-md:px-4" disabled={busy !== null} aria-expanded={asksFirst(action) ? open === action : undefined}
          onclick={() => void press(action)}>{busy === action ? 'Working…' : label(action)}</Button>
      {/each}
    </div>
  {/if}
  {#if open === 'note'}
    <form class="panel" onsubmit={(e) => { e.preventDefault(); if (text.trim()) void run('note', { text }); }}>
      <label for={id('text')}>{MESSAGE_LABEL}</label>
      <textarea id={id('text')} rows="3" maxlength={options.bounds?.note ?? 4000} bind:value={text} disabled={busy !== null}
        aria-describedby={id('hint')}></textarea>
      <span class="hint" id={id('hint')}>{MESSAGE_HINT}</span>
      <div class="actions">
        <Button type="submit" size="sm" class="max-md:min-h-11 max-md:px-4" disabled={busy !== null || !text.trim()}>{busy === 'note' ? 'Sending…' : 'Send'}</Button>
        <Button size="sm" variant="outline" class="max-md:min-h-11 max-md:px-4" disabled={busy !== null} onclick={() => void close()}>Cancel</Button>
      </div>
    </form>
  {:else if open}
    {@const action = open}
    <div class="panel" role="group" aria-label="Confirm: {label(action)}" aria-describedby={id('says')}>
      {#if action === 'budget'}
        <div class="fields">
          <div class="field"><label for={id('total')}>Total budget of the goal (tokens)</label>
            <input id={id('total')} inputmode="numeric" autocomplete="off" bind:value={total} disabled={busy !== null} /></div>
          <div class="field"><label for={id('day')}>Day budget (tokens)</label>
            <input id={id('day')} inputmode="numeric" autocomplete="off" bind:value={day} disabled={busy !== null} /></div>
        </div>
        <p id={id('says')} tabindex="-1" class:wrong={budgetWrong !== null && budgetWrong !== BUDGET_UNCHANGED_TEXT}>
          {budgetWrong ?? confirmText('budget', goal, { driverRunning, total: newTotal, day: newDay })}</p>
        <p class="hint">{budgetNote(answer.limits.session_tokens)}</p>
      {:else}
        <p id={id('says')} tabindex="-1">{confirmText(action, goal, { driverRunning })}</p>
      {/if}
      <div class="actions">
        <Button size="sm" variant={ACTION_TEXT[action].ends ? 'destructive' : 'default'} class="max-md:min-h-11 max-md:px-4"
          disabled={busy !== null || (action === 'budget' && budgetWrong !== null)} onclick={() => void yes(action)}>
          {busy === action ? 'Working…' : `Yes, ${label(action).toLowerCase()}`}</Button>
        <Button size="sm" variant="outline" class="max-md:min-h-11 max-md:px-4" disabled={busy !== null} onclick={() => void close()}>No</Button>
      </div>
    </div>
  {/if}
  {#if said}<p class="result" class:result-err={!said.ok} role={said.ok ? 'status' : 'alert'}>{said.text}</p>{/if}

  {#if session}
    <dl class="facts">
      <div class="fact">
        <dd>{formatNumber(session.tokens)} of {formatNumber(answer.limits.session_tokens)}</dd><dt>tokens</dt>
        <span class="bar" aria-hidden="true"><i style:width="{spentPercent(session.tokens, answer.limits.session_tokens)}%"></i></span>
        <span class="hint">{formatNumber(goal.spent_total)} of {formatNumber(goal.total_budget)} of the goal</span>
      </div>
      <div class="fact">
        <dd>{facts.done} of {facts.given}</dd><dt>tasks done</dt>
        <span class="bar" aria-hidden="true"><i style:width="{facts.given ? Math.round((facts.done / facts.given) * 100) : 0}%"></i></span>
        <span class="hint">{facts.aside ? `${asideText(facts.aside)}, ` : ''}at most {answer.limits.tasks} in a session</span>
      </div>
      <div class="fact">
        <dd>{facts.working} of {facts.members.length}</dd><dt>members working now</dt>
        <span class="hint">at most {answer.limits.members} in the team</span>
      </div>
      <div class="fact">
        <dd>{session.turns} of {answer.limits.rounds}</dd><dt>planning rounds</dt>
      </div>
    </dl>
  {/if}
</section>

{#snippet wholeGoal()}
  <p class="whole"><a href={routeHref('goals', ['g', goal.ref])}>{WHOLE_GOAL_NOTE}</a></p>
{/snippet}
<GoalAsks {goal} {onChanged} title={ASKS_TITLE} yes={YES_LABEL} no={NO_LABEL} tinted after={wholeGoal} />

{#if !session}
  <section class="card" role="status"><p class="empty">{NOT_STARTED_TEXT}</p></section>
{:else}
  <TeamTimeline {answer} {now} bind:step bind:selected />
  <section class="card" aria-labelledby="team-t.{goal.ref}">
    <h3 id="team-t.{goal.ref}">Tasks</h3>
    {#if answer.tasks.length}
      <TeamTasks tasks={answer.tasks} messages={answer.messages} ended={session.ended_at !== null} attachments={goal.attachments} />
    {:else}
      <p class="empty">{session.ended_at ? NO_TASKS_ENDED_TEXT : NO_TASKS_TEXT}</p>
    {/if}
  </section>
  <div class="two">
    <TeamMessages messages={answer.messages} started={session.started_at} bind:step bind:selected />
    <TeamMembers {answer} attachments={goal.attachments} />
  </div>
{/if}

<style>
  .card { background: var(--surface); border: var(--card-border); border-radius: var(--card-radius); box-shadow: var(--card-shadow);
    padding: 1.125rem 1.25rem; margin-bottom: 1rem; min-width: 0; }
  .head { display: flex; align-items: baseline; justify-content: space-between; gap: 0.25rem 1rem; flex-wrap: wrap; }
  .title { display: flex; align-items: baseline; gap: 0.25rem 0.625rem; flex-wrap: wrap; min-width: 0; }
  h2 { font-size: 1.0625rem; font-weight: 650; line-height: 1.2; margin: 0; overflow-wrap: anywhere; }
  h2:focus { outline: none; }
  h3 { font-size: 0.9375rem; font-weight: 650; margin: 0 0 0.5rem; }
  .ref { font-family: var(--font-mono); font-size: 0.8125rem; color: var(--muted); }
  .link, .reason a, .whole a { font-size: 0.8125rem; color: var(--accent-text); border-radius: var(--radius-sm); }
  .link { text-decoration: none; }
  .link:hover { text-decoration: underline; }
  .say { font-size: 0.9375rem; margin: 0.5rem 0 0; max-width: 72ch; }
  .say b { font-weight: 600; }
  .waits { color: var(--waiting); font-weight: 600; }
  .which { display: flex; align-items: center; gap: 0.5rem; flex-wrap: wrap; margin-top: 0.625rem; }
  .which label { font-size: 0.75rem; font-weight: 600; color: var(--muted); }
  .which select { height: 2rem; padding: 0 1.75rem 0 0.5rem; background-color: var(--surface); border: 1px solid var(--field-border);
    border-radius: var(--radius-sm); color: var(--text); font: inherit; font-size: 0.8125rem; }
  .which select:focus-visible { outline: 2px solid var(--focus-ring); outline-offset: 2px; }
  .reason { font-size: 0.8125rem; color: var(--warn-text); margin: 0.5rem 0 0; overflow-wrap: anywhere; }
  .hint { font-size: 0.75rem; color: var(--muted); margin: 0.25rem 0 0; }
  .which .hint { margin: 0; }
  .actions { display: flex; align-items: center; gap: 0.5rem; flex-wrap: wrap; margin-top: 0.75rem; }
  .panel { display: flex; flex-direction: column; gap: 0.375rem; margin-top: 0.75rem; padding: 0.75rem 0.875rem;
    border-radius: var(--card-radius-sm); background: var(--wash); font-size: 0.875rem; max-width: 44rem; }
  .panel p { margin: 0; overflow-wrap: anywhere; }
  .panel p:focus { outline: 2px solid var(--focus-ring); outline-offset: 2px; border-radius: var(--radius-sm); }
  .panel .hint { margin: 0; }
  .panel .actions { margin-top: 0.25rem; }
  .panel label { font-size: 0.75rem; font-weight: 600; color: var(--muted); }
  .panel input, .panel textarea { padding: 0.5rem 0.625rem; background: var(--surface); border: 1px solid var(--field-border);
    border-radius: var(--radius-sm); color: var(--text); font: inherit; font-size: 0.875rem; min-width: 0; width: 100%; }
  .panel input { height: 2.75rem; }
  .panel textarea { resize: vertical; }
  .panel input:focus-visible, .panel textarea:focus-visible { outline: 2px solid var(--focus-ring); outline-offset: 2px; }
  .panel p.wrong { color: var(--warn-text); }
  .fields { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 0.5rem 0.75rem; }
  .field { display: flex; flex-direction: column; gap: 0.25rem; min-width: 0; }
  .result { font-size: 0.8125rem; color: var(--save-ok); margin: 0.5rem 0 0; overflow-wrap: anywhere; }
  .result-err { color: var(--warn-text); }
  .facts { display: grid; grid-template-columns: repeat(4, minmax(0, 1fr)); gap: 0.625rem; margin: 1rem 0 0; }
  .fact { display: flex; flex-direction: column; background: var(--wash); border-radius: var(--card-radius-sm); padding: 0.625rem 0.875rem; min-width: 0; }
  .fact dd { margin: 0; font-size: 0.9375rem; font-weight: 650; font-stretch: 82%; overflow-wrap: anywhere; }
  .fact dt { font-size: 0.75rem; color: var(--muted); }
  .bar { display: block; height: 0.375rem; border-radius: 999px; background: var(--track); overflow: hidden; margin-top: 0.375rem; }
  .bar i { display: block; height: 100%; border-radius: 999px; background: var(--series-0); }
  .whole { margin: 0.625rem 0 0; font-size: 0.8125rem; }
  .empty { color: var(--muted); font-size: 0.875rem; margin: 0; }
  .two { display: grid; grid-template-columns: minmax(0, 1fr) 18.75rem; gap: 1rem; align-items: start; }
  @media (max-width: 1180px) { .two { grid-template-columns: minmax(0, 1fr); } }
  @media (max-width: 768px) {
    .which select { height: 2.75rem; }
    .link { display: inline-flex; align-items: center; min-height: 2.75rem; }
  }
  @media (max-width: 640px) {
    .facts { grid-template-columns: repeat(2, minmax(0, 1fr)); }
    .fields { grid-template-columns: minmax(0, 1fr); }
  }
</style>
