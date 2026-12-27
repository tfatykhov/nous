<script lang="ts">
  import { tick, untrack } from 'svelte';
  import { Button } from '../../lib/ui/button';
  import { fmtUtc } from '../../lib/harness';
  import GoalDeliveryRule from './GoalDeliveryRule.svelte';
  import type {DeliveryRule} from '../../lib/goals';
  import GoalTools from './GoalTools.svelte';
  import GoalSandbox from './GoalSandbox.svelte';
  import GoalActivity from './GoalActivity.svelte';
  import GoalTargets from './GoalTargets.svelte';
  import type { GoalTarget } from '../../lib/goals';
  import GoalServer from './GoalServer.svelte';
  import { serverBody, type ServerChoice } from '../../lib/goals';
  import GoalAsks from './GoalAsks.svelte';
  import GoalFiles from './GoalFiles.svelte';
  import GoalReview from './GoalReview.svelte';
  import Fold from './Fold.svelte';
  import {
    FOLD_DEFAULTS, sessionsSummary, FILES_TITLE, filesSummary,
    ACTION_TEXT, DRIVER_OFF_TEXT, MODE_WORDS, beforeChange, changeLanded, doneText, type LostChange, HELD_TEXT, NO_CHANNEL_TEXT, PENDING_TEXT, PILL, RESUME_BLOCKED_TEXT, budgetProblem,
    deadlineProblem, typedNumber,
    commandsMostHoursLeft, commandsProblem, commandsSentence,
    actorWord, asksFirst, confirmText, deadlineText, formatNumber, formatTokens, fromOwner, goalAction, intervalText,
    journalKindWord, nextSessionText, proposerWord, refusalText, resumeLabel, confirmDoneLabel, sessionOutcomeWord, spanText, spentPercent,
    stateWord, type Action, type GoalAttachment, type GoalDetail, type GoalOptions, type PlanStep, type GoalState,
    ONCE_A_DAY_SESSIONS_NOTE, dailyHint, howOftenText, sessionsBody, sessionsForm, sessionsNote, sessionsPerDayText,
    sessionsProblem, type SessionsBody, type SessionsForm,
    BUDGET_UNCHANGED_TEXT, SESSIONS_UNCHANGED_TEXT, STALL_HINT, zoneWords, TEAM_FIELDS, TEAM_PILL, teamNumbers,
  } from '../../lib/goals';
  import { routeHref } from '../../lib/router';
  import { SANDBOX_TITLE, sandboxSummary } from '../../lib/sandbox_settings';

  // One goal. First, what its sessions wait on the owner for (GoalAsks: approval requests and questions, answered here),
  // then its state and the owner's actions, then its charter, limits, the tools it may use without asking
  // (GoalTools, shown only while the server has per-goal tools on), spend, plan, sessions and journal, and the note
  // box. The buttons are exactly the server's `actions`; an action that spends tokens or ends something says so
  // in a sentence and waits for a Yes. Whether the goal may run any command has a card of its own, with the server's
  // words, Return to contained, which asks nothing first (it narrows what the goal can do), and for a contained goal
  // Allow commands, whose form takes the hours and the server's sentence typed; where the goal cannot be allowed now,
  // the server's reason.
  // For a goal with a team, where the server has the sandbox, what it has of it follows its tools (GoalSandbox).
  // With the server's goal pacing on, Change how it works opens the goal's session settings here, as the budget form
  // does, and sends only what changed.
  // With the server's goal activity panel on (`options.activity`), what the goal is doing now comes under the header
  // (and the run-any-command card, for a goal in that mode; any other goal says it in one line after the panel), then
  // the journal and the note box, then the plan, spend, sessions, charter,
  // limits and tools, each a folding section; the header card, which holds every confirmation, never folds. `tick`
  // is the page poll's last good read: the panel reads on it while a session is open.
  // Every text a session wrote is a text node. Ids of this goal's controls are
  // `goal-<letter>.<ref>[.<action>]`: a ref has no ".", so none can take another's.
  let {
    goal,
    options,
    halted,
    now,
    journalAll,
    onChanged,
    onMore,
    tick: pollTick = null,
  }: {
    goal: GoalDetail;
    options: GoalOptions;
    halted: boolean;
    now: number;
    journalAll: boolean;
    onChanged: () => Promise<void>;
    onMore: () => void;
    tick?: number | null;
  } = $props();

  let folding = $derived(options.activity === true);
  let box = $derived(goal.sandbox && (goal.sandbox.installed || goal.sandbox.allowed) ? goal.sandbox : null);
  /** The files you attached; undefined from a server without them, and then no section. */
  let files = $derived(goal.attachments);
  const LIVE: GoalState[] = ['draft', 'active', 'paused']; // a finished goal takes no new file

  type Note = { text: string; ok: boolean; expect?: string };
  let busy = $state<Action | null>(null);
  let result = $state<Note | null>(null);
  let confirming = $state<Action | null>(null);
  let total = $state('');
  let day = $state('');
  let days = $state('');
  let noteText = $state('');
  let noteResult = $state<Note | null>(null);
  const BLANK: SessionsForm = {
    sessions_per_day: '', gap_minutes: '', jobs_per_day: '', quiet_hours_ok: false, stall_limit: '', daily: false, daily_at: '',
  };
  /** Change how it works: the form as typed, and as it started (the goal's settings when the form was opened). */
  let sessions = $state<SessionsForm>({ ...BLANK });
  let sessionsStart = $state<SessionsForm>({ ...BLANK });

  let driverRunning = $derived(options.driver_running === true);
  let word = $derived(stateWord(goal, driverRunning));
  let held = $derived(goal.team && goal.review?.cycle?.phase === 'held');
  let buttons = $derived(goal.actions.filter((a) => a !== 'note' && a !== 'contained' && a !== 'commands'
    && !(held && goal.pause_reason === 'waiting_for_owner' && a === 'resume')));
  let targets = $state<GoalTarget[]>([]);
  let server = $state<ServerChoice | null>(null);
  let chatTeam = $state(false);
  let chatBox = $state(false);
  let chatOnline = $state(false);
  let modeWords = $derived(options.server?.available && (goal.mode === 'contained' || goal.server) ? null : options.commands?.words ?? null);
  let modeShown = $derived(modeWords !== null || goal.commands.state !== 'off');
  /** With the folding page, a goal in the mode (on, or set on a draft) or that can return to contained keeps the full
   * card under the header; any other goal says what the card would say in one line after what it is doing, with Allow
   * commands under it. */
  let modeCard = $derived(
    !folding || goal.commands.state === 'on' || goal.commands.state === 'set' || goal.actions.includes('contained'),
  );
  // The note's last sentence names Stop now: only where Stop now is offered (not on a draft, nor on a paused goal
  // with no open session).
  let stopNamed = $derived(goal.actions.includes('stop'));
  /** The action whose result line is shown: Return to contained's and Allow commands' are shown with the mode. */
  let resultOf = $state<Action | null>(null);
  let resultOfMode = $derived(resultOf === 'contained' || resultOf === 'commands');

  // Allow commands: the hours and the sentence as typed, checked as the server checks them. The form stays open, with
  // what was typed, after a refusal and while the server does not offer it (another goal took the place).
  let cmd = $derived(options.server?.available ? null : options.commands ?? null);
  let allowing = $state(false);
  let allowHours = $state('');
  let allowTyped = $state('');
  let allowMost = $derived(cmd ? commandsMostHoursLeft(cmd, goal, now) : 0);
  let allowN = $derived(typedNumber(allowHours));
  let allowHoursOk = $derived(Number.isInteger(allowN) && allowN >= 1 && allowN <= allowMost);
  let allowSentence = $derived(cmd && allowHoursOk ? commandsSentence(cmd, allowN) : null);
  let allowWrong = $derived(cmd ? commandsProblem(cmd, allowN, allowTyped, allowMost) : null);
  let allowOffered = $derived(goal.actions.includes('commands'));
  let allowReady = $derived(allowOffered && allowWrong === null);
  /** The refusal just shown is the reason the goal cannot be allowed now: it is said once. */
  let saidBlocked = $derived(resultOf === 'commands' && result !== null && result.text === goal.commands.allow_blocked);
  const allowId = (part: string) => `goal-i.${goal.ref}.${part}`;
  // The goal went into the mode, or finished: nothing is left to allow.
  $effect(() => {
    if (goal.mode !== 'contained' || goal.state === 'done' || goal.state === 'failed' || goal.state === 'cancelled') allowing = false;
  });
  let openSteps = $derived(goal.plan.filter((s) => !closed(s)));
  let closedSteps = $derived(goal.plan.filter(closed));

  // A result that speaks of a state is dropped once the goal shows another.
  $effect(() => {
    const state = goal.state;
    untrack(() => {
      if (result?.expect && result.expect !== state) result = null;
    });
  });

  /** A change whose answer was lost: once a later read shows evidence of that very change (`changeLanded`), its usual
   * result line replaces "No answer came back". Any other change of the goal leaves the sentence in place. */
  let lost = $state<LostChange | null>(null);
  $effect(() => {
    const was = lost;
    if (!was || !changeLanded(was, goal)) return;
    const state = goal.state;
    untrack(() => {
      lost = null;
      if (was.action === 'note') {
        noteResult = { text: ACTION_TEXT.note.done, ok: true };
        if (noteText === was.text) noteText = '';
      } else {
        result = { text: doneText(was.action, goal, was.sessions), ok: true, expect: state };
      }
    });
  });
  const answerLost = (err: unknown) => (err as { status?: number } | null)?.status === undefined;

  function closed(step: PlanStep): boolean {
    return step.closed_session !== undefined || step.status === 'done' || step.status === 'closed';
  }

  const byId = (id: string) => document.getElementById(id);
  const buttonId = (action: Action) => `goal-a.${goal.ref}.${action}`;

  // The budget and deadline forms: the same ranges as the create form (the server's); Yes only for a valid change.
  let newTotal = $derived(typedNumber(total));
  let newDay = $derived(typedNumber(day));
  let newDays = $derived(typedNumber(days));
  let budgetWrong = $derived(budgetProblem(newTotal, newDay, goal, options));
  let deadlineWrong = $derived(deadlineProblem(newDays, options));
  let budgetReady = $derived(budgetWrong === null);
  let deadlineReady = $derived(deadlineWrong === null);
  let sessionsWrong = $derived(sessionsProblem(sessions, sessionsStart, options));
  let sessionsReady = $derived(sessionsWrong === null);
  let zone = $derived(options.pacing?.zone ?? '');
  const sentenceId = () => `goal-s.${goal.ref}`;

  let deliveryRule = $state<DeliveryRule | null>(null);

  async function press(action: Action) {
    if (busy) return;
    if (action === 'approve') {
      deliveryRule = null;
      chatTeam = goal.chat_choices?.team ?? false;
      chatBox = goal.chat_choices?.sandbox ?? false;
      chatOnline = goal.chat_choices?.internet === 'open';
    }
    if (action === 'budget') {
      total = String(goal.total_budget);
      day = String(goal.day_budget);
    }
    if (action === 'deadline') days = '';
    if (action === 'sessions') {
      sessionsStart = sessionsForm(goal, options);
      sessions = { ...sessionsStart };
    }
    if (!asksFirst(action)) return run(action);
    confirming = action;
    await tick();
    // The focus never lands on Yes: on the form's first field, else on the sentence, which is read first.
    (byId(`goal-c.${goal.ref}`)?.querySelector<HTMLElement>('input') ?? byId(sentenceId()))?.focus();
  }

  async function no() {
    const action = confirming;
    confirming = null;
    await tick();
    if (action) byId(buttonId(action))?.focus();
  }

  /** One change: every control of the goal is disabled until it and the reload after it have landed; its result is
   * shown then, beside controls that can be used again. Whether the server made it. */
  async function run(action: Action, body?: object): Promise<boolean> {
    if (busy) return false;
    // The goal's ids are read now: after the awaits below, this pane may show another answer or none.
    const ref = goal.ref;
    const opener = `goal-a.${ref}.${action}`;
    const before = beforeChange(goal);
    const done = doneText(action, goal, action === 'sessions' ? body as SessionsBody : undefined);
    const at = Date.now();
    busy = action;
    confirming = null;
    result = null;
    resultOf = action;
    lost = null;
    let outcome: Note;
    let unanswered = false;
    try {
      const changed = await goalAction(ref, action, body);
      outcome = { text: done, ok: true, expect: changed.state };
    } catch (err) {
      outcome = { text: refusalText(err), ok: false };
      unanswered = answerLost(err);
    }
    await onChanged();
    busy = null;
    result = outcome;
    if (unanswered) {
      const sent = action === 'sessions' ? { sessions: body as SessionsBody } : (body as { total?: number; day?: number; days?: number } | undefined);
      lost = { action, at, before, ...sent };
    }
    await tick();
    (byId(opener) ?? byId(`goal-h.${ref}`))?.focus();
    return outcome.ok;
  }

  async function openAllow() {
    if (busy || allowing) return;
    allowHours = String(Math.min(24, allowMost));
    allowTyped = '';
    allowing = true;
    await tick();
    byId(allowId('hours'))?.focus();
  }

  async function closeAllow() {
    allowing = false;
    await tick();
    byId(buttonId('commands'))?.focus();
  }

  async function allow() {
    if (busy || !allowReady) return; // Enter in a field sends nothing while the button is off
    if (await run('commands', { hours: allowN, confirm: allowTyped })) allowing = false;
    else byId(allowId('typed'))?.focus();
  }

  function yes(action: Action) {
    if (action === 'budget') {
      const body: { total?: number; day?: number } = {};
      if (newTotal !== goal.total_budget) body.total = newTotal;
      if (newDay !== goal.day_budget) body.day = newDay;
      return run('budget', body);
    }
    if (action === 'approve' && (server || deliveryRule || goal.chat_choices || targets.length)) return run('approve', {
      ...(goal.chat_choices && { revision: goal.updated_at, chat_choices: {
        team: chatTeam, sandbox: chatTeam && chatBox, internet: chatTeam && chatBox && chatOnline ? 'open' : 'off',
      } }),
      ...(targets.length && { targets, revision: goal.updated_at }),
      ...(deliveryRule && { delivery_rule: deliveryRule }), ...(server && serverBody(server, goal.updated_at)),
    });
    if (action === 'deadline') return run('deadline', { days: newDays });
    if (action === 'sessions') return run('sessions', sessionsBody(sessions, sessionsStart));
    return run(action);
  }

  async function addNote(e: SubmitEvent) {
    e.preventDefault();
    if (busy || !noteText.trim()) return;
    busy = 'note';
    noteResult = null;
    lost = null;
    const ref = goal.ref;
    const sent = noteText;
    const before = beforeChange(goal);
    const at = Date.now();
    let outcome: Note;
    let unanswered = false;
    try {
      await goalAction(ref, 'note', { text: sent });
      noteText = '';
      outcome = { text: ACTION_TEXT.note.done, ok: true };
    } catch (err) {
      outcome = { text: refusalText(err), ok: false };
      unanswered = answerLost(err);
    }
    await onChanged();
    busy = null;
    noteResult = outcome;
    if (unanswered) lost = { action: 'note', at, before, text: sent };
  }

  const YES: Record<Action, string> = {
    approve: 'Yes, approve',
    'run-now': 'Yes, run a session now',
    resume: 'Yes, resume',
    'confirm-done': 'Yes, it is done',
    finish: 'Yes, finish the goal',
    pause: 'Yes, pause',
    stop: 'Yes, stop now',
    budget: 'Yes, change the budget',
    sessions: 'Yes, change how it works',
    deadline: 'Yes, extend the deadline',
    note: 'Yes, add the note',
    cancel: 'Yes, cancel the goal',
    contained: 'Yes, return to contained',
    commands: 'Yes, allow it',
  };

  /** The action that moves a goal forward is drawn filled, the rest outlined. Waiting for the owner, that is Confirm
   * done, not "Not done yet". */
  const primary = (action: Action) =>
    action === 'approve' || action === 'confirm-done' || (action === 'resume' && goal.pause_reason !== 'waiting_for_owner');
  const label = (action: Action) =>
    action === 'resume' ? resumeLabel(goal) : action === 'confirm-done' ? confirmDoneLabel(goal) : ACTION_TEXT[action].label;
  /** The confirmation's Yes: a goal that runs every day confirms today, and a goal waiting for the owner keeps working. */
  const yesLabel = (action: Action) =>
    action === 'resume' && goal.pause_reason === 'waiting_for_owner' ? 'Yes, keep working'
      : action === 'confirm-done' && goal.recurring ? 'Yes, today is done' : YES[action];
  /** Drawn as a warning when it ends something for good; closing one day of a daily goal does not. */
  const ends = (action: Action) => ACTION_TEXT[action].ends && !(action === 'confirm-done' && goal.recurring);
  const sessionLength = (start: string | null, end: string | null) =>
    start && end ? spanText(new Date(end).getTime() - new Date(start).getTime()) : start ? 'running' : '';
</script>

<!-- Escape closes an open confirmation, as No does. -->
<svelte:window onkeydown={(e) => {
  if (e.key !== 'Escape' || busy !== null) return;
  if (confirming) void no();
  else if (allowing) void closeAllow();
}} />

{#snippet line(n: Note | null)}
  {#if n}<p class="result" class:result-err={!n.ok} role={n.ok ? 'status' : 'alert'}>{n.text}</p>{/if}
{/snippet}

{#snippet refs(evidence: string[] | undefined)}
  {#if evidence?.length}
    <ul class="refs" aria-label="Evidence">{#each evidence as ref, i (i)}<li><code>{ref}</code></li>{/each}</ul>
  {/if}
{/snippet}

<!-- A contained goal's Allow commands: the button, beside what the mode is; under both its form (the hours, the sentence
     typed) when pressed, or why the goal cannot be allowed now. Nothing where the server has no words for it. -->
{#snippet allowButton()}
  {#if cmd && (allowOffered || allowing)}
    <Button id={buttonId('commands')} data-action="commands" size="sm" variant="outline" class="max-md:min-h-11 max-md:px-4"
      disabled={busy !== null || !allowOffered} aria-expanded={allowing} onclick={() => void openAllow()}>
      {cmd.words.allow}
    </Button>
  {/if}
{/snippet}
{#snippet allowPart()}
  {#if cmd && allowing}
    <form class="confirm allow" aria-label="Confirm: {cmd.words.allow}" aria-describedby={allowId('desc')}
      onsubmit={(e) => { e.preventDefault(); void allow(); }} novalidate>
      <p class="description" id={allowId('desc')}>{cmd.words.description}</p>
      <div class="field">
        <label for={allowId('hours')}>{goal.state === 'draft' ? cmd.words.hours : cmd.words.hours_now}</label>
        <div class="hours-row">
          <input id={allowId('hours')} inputmode="numeric" autocomplete="off" bind:value={allowHours} disabled={busy !== null}
            aria-describedby="{allowId('hint')} {allowId('when')}" aria-invalid={!allowHoursOk} />
          <span class="hint" class:wrong={!allowHoursOk} id={allowId('hint')} role="status">{allowHoursOk ? `1 to ${allowMost}` : allowWrong}</span>
        </div>
        <p class="hint" id={allowId('when')}>
          {goal.state === 'draft' ? cmd.words.allow_draft
            : goal.state === 'active' ? `${cmd.words.allow_live} ${cmd.words.allow_session}` : cmd.words.allow_live}
        </p>
      </div>
      <div class="field">
        <label for={allowId('typed')}>Type this sentence to allow it</label>
        {#if allowSentence}<p class="sentence" id={allowId('text')}>{allowSentence}</p>{/if}
        <input id={allowId('typed')} bind:value={allowTyped} autocomplete="off" autocapitalize="off" spellcheck="false" disabled={busy !== null}
          aria-describedby={allowSentence ? allowId('text') : undefined} />
      </div>
      {#if resultOfMode}{@render line(result)}{/if}
      <div class="actions">
        <Button type="submit" size="sm" class="max-md:min-h-11 max-md:px-4" disabled={busy !== null || !allowReady}>
          {busy === 'commands' ? 'Working…' : YES.commands}</Button>
        <Button variant="outline" size="sm" class="max-md:min-h-11 max-md:px-4" disabled={busy !== null} onclick={() => void closeAllow()}>No</Button>
      </div>
    </form>
  {/if}
  {#if cmd && goal.commands.allow_blocked && !saidBlocked}<p class="hint">{goal.commands.allow_blocked}</p>{/if}
  {#if resultOfMode && !(cmd && allowing)}{@render line(result)}{/if}
{/snippet}

<!-- What each section holds, under its heading: in a card of its own, or in a folding section. -->
{#snippet filesPart(list: GoalAttachment[])}
  <GoalFiles ref={goal.ref} files={list} canAdd={LIVE.includes(goal.state)} {onChanged} />
{/snippet}

{#snippet charterPart()}
  <dl class="facts">
    <dt>Objective</dt><dd class="text">{goal.objective}</dd>
    <dt>What done looks like</dt><dd class="text">{goal.done_when}</dd>
    <dt>Questions and reports go to</dt>
    <dd>{goal.origin_channel ?? (options.has_default_channel ? 'The default chat' : 'Nowhere: no channel is set')}</dd>
    {#if goal.standing_resources}
      <dt>Resource access</dt><dd>Follows the standing access setting under Team in Limits.</dd>
    {/if}
    {#if goal.team_formation}
      <dt>Team formation</dt><dd>{goal.team_formation.state === 'eligible' ? 'Nous may form a team if needed.'
        : goal.team_formation.state === 'requested' ? 'Nous requested a team for the next session.' : 'Nous formed a team.'}</dd>
    {/if}
    {#if goal.delivery_rule}
      <dt>Telegram delivery</dt><dd>Step {goal.delivery_rule.step_id} sends <code>{goal.delivery_rule.artifact_path}</code>
        to chat {goal.delivery_rule.chat_id}{goal.delivery_rule.required_steps.length ? ' after ' + goal.delivery_rule.required_steps.join(', ') : ''}.
        {#if goal.delivery_rule.video}Delivery requires verified MP4 frames{goal.delivery_rule.video === "video_with_audio" ? " and a decoded audio track" : ""}.{/if}
        All plan steps must be settled before automatic completion.</dd>
      <dt>Last delivery</dt><dd>
        {#if goal.last_delivery}
          {goal.last_delivery.state === 'unknown' ? 'Outcome unknown. Check the destination chat before taking further action. The goal will not retry automatically.'
            : goal.last_delivery.state === 'refused' ? 'Telegram refused the delivery.' : 'Sent.'}
          Chat {goal.last_delivery.chat_id}, <code>{goal.last_delivery.path}</code>,
          SHA-256 <code>{goal.last_delivery.sha256}</code>.
          {#if goal.last_delivery.message_id}Message {goal.last_delivery.message_id}.{/if}
          {#if goal.last_delivery.media_evidence}
            Verified MP4, {goal.last_delivery.media_evidence.duration_seconds} seconds,
            {goal.last_delivery.media_evidence.samples.length} frame samples.
            {goal.last_delivery.media_evidence.audio_checked ? 'Audio sample decoded.' : ''}
          {/if}
          {#if goal.last_delivery.sent_at}{fmtUtc(goal.last_delivery.sent_at)}.{/if}
        {:else}No delivery recorded.{/if}
      </dd>
    {/if}
    <dt>Proposed by</dt><dd>{proposerWord(goal.proposed_by)}</dd>
  </dl>
{/snippet}

{#snippet limitsPart()}
  <dl class="facts">
    <dt>Total budget</dt><dd>{formatTokens(goal.total_budget)}</dd>
    <dt>Day budget</dt><dd>{formatTokens(goal.day_budget)}</dd>
    <dt>Deadline</dt><dd>{goal.deadline_at ? `${fmtUtc(goal.deadline_at)}. ${deadlineText(goal, now)}` : `${goal.deadline_days} days from approval`}</dd>
    {#if goal.daily_at !== undefined}<dt>How often</dt><dd>{howOftenText(goal, options)}</dd>{/if}
    <dt>Sessions per day</dt><dd>{sessionsPerDayText(goal)}</dd>
    <dt>Shortest gap between sessions</dt><dd>{intervalText(goal.min_interval_seconds)}</dd>
    <dt>Job launches per day</dt><dd>{goal.jobs_per_day}</dd>
    <dt>Quiet hours</dt><dd>{goal.quiet_hours_ok ? 'Sessions may start in quiet hours' : 'No session starts in quiet hours'}</dd>
    <dt>Stall limit</dt><dd>{goal.stall_limit} sessions</dd>
    <dt>Mode</dt><dd>{MODE_WORDS[goal.mode] ?? goal.mode}</dd>
    {#if goal.team_limits}
      <dt>Team</dt><dd>{teamNumbers(goal.team_limits).map((n) => `${n.label}: ${n.value}`).join('. ')}.</dd>
    {/if}
  </dl>
{/snippet}

{#snippet spendPart()}
  <div class="spend">
    <span>Today</span>
    <span class="meter" aria-hidden="true"><span class="fill" class:full={goal.spent_today >= goal.day_budget} style:width="{spentPercent(goal.spent_today, goal.day_budget)}%"></span></span>
    <span>{formatNumber(goal.spent_today)} of {formatTokens(goal.day_budget)}</span>
    <span>In all</span>
    <span class="meter" aria-hidden="true"><span class="fill" class:full={goal.spent_total >= goal.total_budget} style:width="{spentPercent(goal.spent_total, goal.total_budget)}%"></span></span>
    <span>{formatNumber(goal.spent_total)} of {formatTokens(goal.total_budget)}</span>
  </div>
  <p class="hint">{goal.spend_note}</p>
{/snippet}

{#snippet planPart()}
  {#if goal.plan.length === 0}
    <p class="hint">No plan yet. A session writes one.</p>
  {:else}
    <ul class="steps">
      {#each openSteps as step, i (i)}
        <li><span class="step-state">{step.status ?? 'open'}</span> <span class="text">{step.text ?? ''}</span></li>
      {/each}
      {#each closedSteps as step, i (i)}
        <li class="step-closed">
          <span class="step-state">{step.status ?? 'closed'}</span> <span class="text">{step.text ?? ''}</span>
          {#if step.closed_session !== undefined}<span class="hint">Closed in session {step.closed_session}.</span>{/if}
          {@render refs(step.evidence)}
        </li>
      {/each}
    </ul>
  {/if}
{/snippet}

{#snippet sessionsPart()}
  {#if goal.sessions_total > goal.sessions.length}<p class="hint">Showing the newest {goal.sessions.length} of {goal.sessions_total}.</p>{/if}
  {#if goal.sessions.length === 0}
    <p class="hint">No session has run yet.</p>
  {:else}
    <ul class="sessions">
      {#each goal.sessions as s (s.n)}
        <li>
          <span class="session-n">Session {s.n}</span>
          <span>{fmtUtc(s.started_at)}{sessionLength(s.started_at, s.ended_at) ? `, ${sessionLength(s.started_at, s.ended_at)}` : ''}</span>
          <span>{sessionOutcomeWord(s.outcome)}</span>
          <span>{formatTokens(s.spent)}, {s.steps_closed} step{s.steps_closed === 1 ? '' : 's'} closed</span>
          {#if s.summary}
            <details class="summary"><summary>Summary</summary><p class="text">{s.summary}</p></details>
          {/if}
        </li>
      {/each}
    </ul>
  {/if}
{/snippet}

{#snippet journalPart()}
  {#if goal.journal.length === 0}
    <p class="hint">Nothing written yet.</p>
  {:else}
    <ul class="journal">
      {#each goal.journal as row (row.seq)}
        <li class:own={fromOwner(row)}>
          <span class="journal-head">
            <span class="kind">{journalKindWord(row.kind)}</span>
            <span>{actorWord(row.actor)}{row.session_n !== null ? `, session ${row.session_n}` : ''}</span>
            <span class="when">{fmtUtc(row.created_at)}</span>
          </span>
          <p class="text">{row.text}</p>
          {@render refs(row.evidence)}
        </li>
      {/each}
    </ul>
    {#if goal.journal.length >= (journalAll ? 200 : 50)}<p class="hint">Showing the newest {goal.journal.length} entries.</p>{/if}
    {#if !journalAll && goal.journal.length >= 50}
      <div class="actions">
        <Button variant="outline" size="sm" class="max-md:min-h-11 max-md:px-4" onclick={onMore}>Show more</Button>
      </div>
    {/if}
  {/if}
{/snippet}

<section class="goal" aria-labelledby="goal-h.{goal.ref}">
  {#if held && goal.review?.cycle}
    <GoalReview ref={goal.ref} review={goal.review} cycle={goal.review.cycle} {onChanged}
      staysPaused={goal.state === 'paused' && goal.pause_reason !== 'waiting_for_owner'} />
  {/if}
  <GoalAsks {goal} {onChanged} />
  <div class="card">
    <div class="goal-head">
      <h2 id="goal-h.{goal.ref}" tabindex="-1">{goal.title}</h2>
      {#if goal.help_counts}
        <p class="hint">Asked you {goal.help_counts.asked} {goal.help_counts.asked === 1 ? 'time' : 'times'}, solved {goal.help_counts.solved} by itself</p>
      {/if}
      {#each goal.targets ?? [] as target}
        <p class="hint">Allowed to {target.action} to {target.where}</p>
      {/each}
      <span class="ref">{goal.ref}</span>
    </div>
    <div class="state">
      <span class="status-pill {PILL[word.tone]}">{word.text}</span>
      {#if halted && goal.state === 'active'}<span class="status-pill status-pill--warn">{HELD_TEXT}</span>{/if}
      {#if nextSessionText(goal, now, driverRunning)}<span class="when">{nextSessionText(goal, now, driverRunning)}</span>{/if}
    </div>
    {#if goal.team}<p class="team"><span class="status-pill">{TEAM_PILL}</span> It is worked on with a team. <a href={routeHref('teams', [goal.ref])}>Open the team</a></p>{/if}
    {#if goal.pause_sentence}<p class="reason">{goal.pause_sentence}</p>{/if}
    {#if goal.pending_request}<p class="reason">{PENDING_TEXT[goal.pending_request]}</p>{/if}
    {#if !driverRunning && (goal.state === 'draft' || goal.state === 'active')}<p class="reason">{DRIVER_OFF_TEXT}</p>{/if}
    {#if goal.state === 'draft' && !goal.actions.includes('approve')}<p class="reason">{NO_CHANNEL_TEXT}</p>{/if}

    {#if buttons.length || goal.resume_blocked}
      <div class="actions">
        {#each buttons as action (action)}
          <Button id={buttonId(action)} data-action={action} size="sm"
            variant={primary(action) ? 'default' : 'outline'}
            class="max-md:min-h-11 max-md:px-4 {action === 'cancel' || action === 'finish' ? 'hover:border-[var(--err-text)] hover:text-[var(--err-text)]' : ''}"
            disabled={busy !== null} aria-expanded={asksFirst(action) ? confirming === action : undefined}
            onclick={() => void press(action)}>
            {busy === action ? 'Working…' : label(action)}
          </Button>
        {/each}
        {#if goal.state === 'paused' && goal.resume_blocked}
          <Button id={buttonId('resume')} data-action="resume-blocked" size="sm" variant="outline" class="max-md:min-h-11 max-md:px-4"
            disabled aria-describedby="goal-r.{goal.ref}">{label('resume')}</Button>
          <span class="hint" id="goal-r.{goal.ref}">{RESUME_BLOCKED_TEXT[goal.resume_blocked]}</span>
        {/if}
      </div>
    {/if}

    {#if confirming}
      {@const action = confirming}
      <div class="confirm" id="goal-c.{goal.ref}" role="group" aria-label="Confirm: {label(action)}" aria-describedby={sentenceId()}>
        {#if action === 'budget'}
          <div class="fields">
            <div class="field">
              <label for="goal-t.{goal.ref}">Total budget (tokens)</label>
              <input id="goal-t.{goal.ref}" inputmode="numeric" autocomplete="off" bind:value={total} disabled={busy !== null} />
            </div>
            <div class="field">
              <label for="goal-d.{goal.ref}">Day budget (tokens)</label>
              <input id="goal-d.{goal.ref}" inputmode="numeric" autocomplete="off" bind:value={day} disabled={busy !== null} />
            </div>
          </div>
          <p id={sentenceId()} tabindex="-1" class:wrong={!budgetReady && budgetWrong !== BUDGET_UNCHANGED_TEXT}>{budgetReady ? confirmText('budget', goal, { driverRunning, total: newTotal, day: newDay }) : budgetWrong}</p>
        {:else if action === 'deadline'}
          <div class="field">
            <label for="goal-e.{goal.ref}">More days</label>
            <input id="goal-e.{goal.ref}" inputmode="numeric" autocomplete="off" bind:value={days} disabled={busy !== null} />
          </div>
          {#if goal.server}<p>Server work also extends to the new deadline.</p>{/if}
          <p id={sentenceId()} tabindex="-1" class:wrong={!deadlineReady}>{deadlineReady ? confirmText('deadline', goal, { driverRunning, days: newDays, now }) : deadlineWrong}</p>
        {:else if action === 'sessions'}
          <!-- Fixed-width columns, inputs in line; sessions per day last, so hiding it for once a day moves no other field. -->
          <div class="numbers">
            {#if options.pacing}
            <div class="field">
              <label for="goal-g.{goal.ref}">Shortest gap (minutes)</label>
              <input id="goal-g.{goal.ref}" inputmode="numeric" autocomplete="off" bind:value={sessions.gap_minutes} disabled={busy !== null} />
            </div>
            <div class="field">
              <label for="goal-j.{goal.ref}">Job launches per day</label>
              <input id="goal-j.{goal.ref}" inputmode="numeric" autocomplete="off" bind:value={sessions.jobs_per_day} disabled={busy !== null} />
            </div>
            <div class="field">
              <label for="goal-k.{goal.ref}">Stall limit</label>
              <input id="goal-k.{goal.ref}" inputmode="numeric" autocomplete="off" bind:value={sessions.stall_limit} disabled={busy !== null}
                aria-describedby="goal-y.{goal.ref}" />
            </div>
            {/if}
            {#if goal.team_limits}
              {#each TEAM_FIELDS as { key, label } (key)}
                <div class="field">
                  <label for="goal-{key}-{goal.ref}">{label}</label>
                  <input id="goal-{key}-{goal.ref}" inputmode="numeric" autocomplete="off" bind:value={sessions[key]} disabled={busy !== null} />
                </div>
              {/each}
            {/if}
            {#if options.pacing && !sessions.daily}
              <div class="field">
                <label for="goal-p.{goal.ref}">Sessions per day</label>
                <input id="goal-p.{goal.ref}" inputmode="numeric" autocomplete="off" bind:value={sessions.sessions_per_day} disabled={busy !== null} />
              </div>
            {/if}
          </div>
          {#if options.pacing}
          <p class="hint" id="goal-y.{goal.ref}">{STALL_HINT}</p>
          <label class="check">
            <input id="goal-q.{goal.ref}" type="checkbox" bind:checked={sessions.quiet_hours_ok} disabled={busy !== null} />
            Sessions may start in quiet hours
          </label>
          <fieldset class="often" disabled={busy !== null}>
            <legend>How often</legend>
            <label class="check">
              <input type="radio" name="goal-o.{goal.ref}" checked={!sessions.daily} onchange={() => { sessions.daily = false; }} />
              As often as its limits allow
            </label>
            <label class="check">
              <input type="radio" name="goal-o.{goal.ref}" checked={sessions.daily} onchange={() => { sessions.daily = true; }} />
              Once a day
            </label>
            {#if sessions.daily}
              <div class="field">
                <label for="goal-w.{goal.ref}">Time of day</label>
                <div class="time-row">
                  <input id="goal-w.{goal.ref}" type="time" bind:value={sessions.daily_at}
                    aria-describedby="{zone ? `goal-z.${goal.ref} ` : ''}goal-x.{goal.ref}" />
                  {#if zone}<span class="zone" id="goal-z.{goal.ref}">{zoneWords(zone)}</span>{/if}
                </div>
              </div>
              <p class="hint" id="goal-x.{goal.ref}">{dailyHint('change')}</p>
              <p class="hint">{ONCE_A_DAY_SESSIONS_NOTE}</p>
            {/if}
          </fieldset>
          {/if}
          <p id={sentenceId()} tabindex="-1" class:wrong={!sessionsReady && sessionsWrong !== SESSIONS_UNCHANGED_TEXT}>
            {sessionsReady ? sessionsNote(sessions, sessionsStart, goal.actions.includes('run-now')) : sessionsWrong}</p>
        {:else}
          {#if action === 'approve' && goal.chat_choices}
            <fieldset disabled={busy !== null}>
              <legend>From your chat</legend>
              <label><input type="checkbox" bind:checked={chatTeam} /> Work with a team</label>
              {#if chatTeam}
                <label><input type="checkbox" bind:checked={chatBox} /> Run commands in the sandbox</label>
                {#if chatBox}
                  <label><input type="checkbox" bind:checked={chatOnline} /> Allow internet in the sandbox</label>
                  <p>The home network stays closed.</p>
                {/if}
              {/if}
              {#if goal.chat_choices.server && !options.server?.available}<p>Server work is unavailable and will stay off.</p>{/if}
            </fieldset>
          {/if}
          {#if action === 'approve'}
            <GoalTargets offered={goal.chat_choices?.targets} text={[goal.title, goal.objective, goal.done_when].join(' ')} bind:targets disabled={busy !== null} />
          {/if}
          {#if action === 'approve' && options.server && goal.mode === 'contained'}
            <GoalServer options={options.server} initial={goal.chat_choices?.server} team={goal.chat_choices ? chatTeam : goal.team} bind:choice={server} disabled={busy !== null} />
          {/if}
          {#if action === 'approve' && goal.team && options.team?.delivery_available && !goal.delivery_rule}
            <GoalDeliveryRule bind:rule={deliveryRule} />
          {:else if action === 'approve' && goal.delivery_rule}
            {#if goal.delivery_rule.video}<p>Deliver a verified MP4 video{goal.delivery_rule.video === "video_with_audio" ? " with a required audio track" : ""}.</p>{/if}
            <p>Approval authorizes step {goal.delivery_rule.step_id} to send <code>{goal.delivery_rule.artifact_path}</code> to chat {goal.delivery_rule.chat_id}
              {goal.delivery_rule.required_steps.length ? 'after ' + goal.delivery_rule.required_steps.join(', ') : ''}.</p>
          {/if}
          <p id={sentenceId()} tabindex="-1">{confirmText(action, goal, { driverRunning })}</p>
        {/if}
        <div class="actions">
          <Button size="sm" class="max-md:min-h-11 max-md:px-4" variant={ends(action) ? 'destructive' : 'default'}
            disabled={busy !== null || (action === 'approve' && !!server?.problem) || (action === 'budget' && !budgetReady) || (action === 'deadline' && !deadlineReady) || (action === 'sessions' && !sessionsReady)}
            onclick={() => void yes(action)}>{yesLabel(action)}</Button>
          <Button variant="outline" size="sm" class="max-md:min-h-11 max-md:px-4" onclick={() => void no()}>No</Button>
        </div>
      </div>
    {/if}
    {#if !resultOfMode}{@render line(result)}{/if}
  </div>

  {#if options.server && goal.mode === 'contained' && (goal.state === 'active' || goal.state === 'paused')}
    <div class="card">
      <GoalServer options={options.server} team={goal.team} bind:choice={server} disabled={busy !== null} />
      {#if server}
        <Button size="sm" class="max-md:min-h-11 max-md:px-4" disabled={busy !== null || !!server.problem}
          onclick={() => server && run('commands', serverBody(server, goal.updated_at))}>Allow server work</Button>
      {/if}
      {#if resultOfMode}{@render line(result)}{/if}
    </div>
  {/if}
  {#if modeShown && modeCard}
    <div class="card mode-card" aria-labelledby="goal-m.{goal.ref}">
      <h3 id="goal-m.{goal.ref}">{modeWords?.heading ?? MODE_WORDS.commands}</h3>
      <div class="mode-row">
        <p class="mode-says" class:mode-on={goal.commands.state === 'on'}>{goal.commands.says}</p>
        {@render allowButton()}
      </div>
      {#if goal.commands.state === 'on' || goal.commands.state === 'set'}
        {#if goal.server}
          <p class="hint">Keys for programs {goal.server.keys.join(', ') || 'none'}</p>
          {#if goal.server.needed.length}<p class="hint">Still needed {goal.server.needed.join(', ')}</p>{/if}
          <p class="hint">Outside spending limit {(goal.server.cents / 100).toFixed(2)} dollars. Program charges are not measured.</p>
          {#if goal.server_cost}
            <p class="hint">Estimated cost of priced Nous model calls {goal.server_cost.known.toFixed(2)} dollars.
              {goal.server_cost.incomplete ? 'Some usage or prices are unavailable.' : ''}</p>
          {/if}
          {#if goal.server.memories}<p class="hint">Private memories allowed for {goal.server.companies.join(', ')}.</p>{/if}
          <p class="hint">{options.server?.stop}</p>
        {:else if modeWords}<p class="hint">{modeWords.description}</p>{/if}
        {#if goal.commands.not_usable_why}<p class="reason">{goal.commands.not_usable_why}</p>{/if}
        {#if modeWords}<p class="hint">{modeWords.stops}</p>{/if}
      {/if}
      {#if goal.actions.includes('contained')}
        <div class="actions">
          <Button id={buttonId('contained')} data-action="contained" size="sm" variant="outline" class="max-md:min-h-11 max-md:px-4"
            disabled={busy !== null} aria-describedby="goal-n.{goal.ref}" onclick={() => void run('contained')}>
            {busy === 'contained' ? 'Working' : (modeWords?.return ?? ACTION_TEXT.contained.label)}
          </Button>
        </div>
        {#if modeWords}<p class="hint" id="goal-n.{goal.ref}">{stopNamed ? `${modeWords.return_note} ${modeWords.return_stop}` : modeWords.return_note}</p>{/if}
      {/if}
      {@render allowPart()}
    </div>
  {/if}

  <!-- A team's goal: whether review is active, and its cycle under review, right after what the owner can do. -->
  {#if !held && goal.team && goal.review?.cycle}<GoalReview ref={goal.ref} review={goal.review} cycle={goal.review.cycle} {onChanged} />{/if}

  {#if folding}
    <GoalActivity {goal} {now} tick={pollTick} />
    {#if modeShown && !modeCard}
      <div class="mode-line">
        <div class="mode-row">
          <p class="mode-text">{modeWords?.heading ?? MODE_WORDS.commands}: {goal.commands.says}</p>
          {@render allowButton()}
        </div>
        {@render allowPart()}
      </div>
    {/if}
    <Fold id="journal" refOf={goal.ref} title="Journal" defaultOpen={FOLD_DEFAULTS.journal}>{@render journalPart()}</Fold>
  {:else}
    <div class="card">
      <h3>Charter</h3>
      {@render charterPart()}
    </div>

    {#if files}
      <div class="card">
        <h3>{FILES_TITLE}</h3>
        {@render filesPart(files)}
      </div>
    {/if}

    <div class="card">
      <h3>Limits</h3>
      {@render limitsPart()}
    </div>

    <GoalTools {goal} team={goal.team === true} />

    {#if box}
      <div class="card">
        <h3>{SANDBOX_TITLE}</h3>
        <GoalSandbox goal={{ ref: goal.ref, sandbox: box }} publicOnly={!goal.team} {onChanged} />
      </div>
    {/if}

    <div class="card">
      <h3>Spend</h3>
      {@render spendPart()}
    </div>

    <div class="card">
      <h3>Plan</h3>
      {@render planPart()}
    </div>

    <div class="card">
      <h3>Sessions</h3>
      {@render sessionsPart()}
    </div>

    <div class="card">
      <h3>Journal</h3>
      {@render journalPart()}
    </div>
  {/if}

  {#if goal.actions.includes('note')}
    <div class="card">
      <form onsubmit={addNote}>
        <div class="field">
          <label for="goal-n.{goal.ref}">A note for the next session</label>
          <textarea id="goal-n.{goal.ref}" rows="3" maxlength={options.bounds?.note ?? 4000} bind:value={noteText} disabled={busy !== null}></textarea>
        </div>
        <div class="actions">
          <Button type="submit" size="sm" variant="outline" class="max-md:min-h-11 max-md:px-4" disabled={busy !== null || !noteText.trim()}>
            {busy === 'note' ? 'Adding…' : 'Add note'}
          </Button>
        </div>
        {@render line(noteResult)}
      </form>
    </div>
  {/if}

  {#if folding}
    <Fold id="plan" refOf={goal.ref} title="Plan" defaultOpen={FOLD_DEFAULTS.plan}>{@render planPart()}</Fold>
    <Fold id="spend" refOf={goal.ref} title="Spend" defaultOpen={FOLD_DEFAULTS.spend}>{@render spendPart()}</Fold>
    <Fold id="sessions" refOf={goal.ref} title="Sessions" summary={sessionsSummary(goal.sessions_total)} defaultOpen={FOLD_DEFAULTS.sessions}>
      {@render sessionsPart()}
    </Fold>
    <Fold id="charter" refOf={goal.ref} title="Charter" defaultOpen={FOLD_DEFAULTS.charter}>{@render charterPart()}</Fold>
    {#if files}
      <Fold id="files" refOf={goal.ref} title={FILES_TITLE} summary={filesSummary(files.length)} defaultOpen={FOLD_DEFAULTS.files}>
        {@render filesPart(files)}
      </Fold>
    {/if}
    <Fold id="limits" refOf={goal.ref} title="Limits" defaultOpen={FOLD_DEFAULTS.limits}>{@render limitsPart()}</Fold>
    <GoalTools {goal} fold team={goal.team === true} />
    {#if box}
      <Fold id="sandbox" refOf={goal.ref} title={SANDBOX_TITLE} summary={sandboxSummary(box.allowed)} defaultOpen={FOLD_DEFAULTS.sandbox}>
        <GoalSandbox goal={{ ref: goal.ref, sandbox: box }} publicOnly={!goal.team} {onChanged} />
      </Fold>
    {/if}
  {/if}
</section>

<style>
  .goal { min-width: 0; }
  .card { background: var(--surface); border: var(--card-border); border-radius: var(--card-radius); box-shadow: var(--card-shadow);
    padding: 1.125rem 1.25rem; margin-bottom: 1.25rem; min-width: 0; }
  .goal-head { display: flex; align-items: baseline; gap: 0.5rem 0.75rem; flex-wrap: wrap; }
  h2 { font-size: 1rem; font-weight: 650; margin: 0; overflow-wrap: anywhere; }
  h2:focus { outline: none; }
  h3 { font-size: 0.9375rem; font-weight: 650; margin: 0 0 0.5rem; }
  .ref { font-family: var(--font-mono); font-size: 0.8125rem; color: var(--muted); }
  .state { display: flex; align-items: center; gap: 0.375rem 0.5rem; flex-wrap: wrap; margin-top: 0.5rem; }
  .when { font-size: 0.75rem; color: var(--muted); }
  .team { display: flex; align-items: center; gap: 0.25rem 0.5rem; flex-wrap: wrap; font-size: 0.8125rem; margin: 0.5rem 0 0; }
  .team a { color: var(--accent-text); }
  .reason { font-size: 0.8125rem; color: var(--muted); margin: 0.5rem 0 0; overflow-wrap: anywhere; }
  .hint { font-size: 0.75rem; color: var(--muted); margin: 0.25rem 0 0; }
  .mode-row { display: flex; align-items: center; gap: 0.5rem 0.75rem; flex-wrap: wrap; }
  .mode-says { font-size: 0.875rem; margin: 0; }
  .mode-card .hint { max-width: 80ch; }
  .mode-line { margin: -0.5rem 0 1.25rem; padding: 0 1.25rem; font-size: 0.8125rem; color: var(--muted); }
  .mode-text { margin: 0; overflow-wrap: anywhere; }
  .mode-says.mode-on { font-weight: 600; color: var(--warn-text); }
  .actions { display: flex; align-items: center; gap: 0.5rem; flex-wrap: wrap; margin-top: 0.75rem; }
  .confirm { margin-top: 0.75rem; padding: 0.75rem 0.875rem; border-radius: var(--card-radius-sm); background: var(--wash); font-size: 0.875rem; }
  .confirm p { margin: 0.5rem 0 0; }
  .confirm p:focus { outline: 2px solid var(--focus-ring); outline-offset: 2px; border-radius: var(--radius-sm); }
  .confirm p.wrong { color: var(--warn-text); }
  .confirm .actions { margin-top: 0.5rem; }
  .allow { gap: 0.75rem; max-width: 36rem; color: var(--text); }
  /* On the folding page the line is on the paper, so its form is a card of its own, its edges the other cards'. */
  .mode-line .allow { margin: 0.75rem -1.25rem 0; max-width: 38.5rem; padding: 1.125rem 1.25rem; background: var(--surface); border: var(--card-border); border-radius: var(--card-radius);
    box-shadow: var(--card-shadow); }
  .allow p { margin: 0; overflow-wrap: anywhere; }
  .allow .field { flex: none; }
  .hours-row { display: flex; align-items: center; gap: 0.25rem 0.75rem; flex-wrap: wrap; }
  .hours-row input { width: 6rem; }
  .hours-row .hint { margin: 0; }
  .allow .actions { margin-top: 0; }
  .allow input[aria-invalid='true'] { border-color: var(--warn-text); }
  .allow .description { font-size: 0.8125rem; line-height: 1.5; color: var(--warn-text); }
  .allow .hint.wrong { color: var(--warn-text); }
  .allow .sentence { font-family: var(--font-mono); font-size: 0.8125rem; }
  .fields { display: flex; gap: 0.5rem 0.75rem; flex-wrap: wrap; }
  .check { display: inline-flex; align-items: center; gap: 0.5rem; margin-top: 0.5rem; font-size: 0.875rem; cursor: pointer; }
  .check input { width: 1rem; height: 1rem; }
  .often { display: flex; flex-direction: column; align-items: flex-start; gap: 0.125rem; border: 0; margin: 0.5rem 0 0;
    padding: 0; min-width: 0; }
  .often legend { font-size: 0.75rem; font-weight: 600; color: var(--muted); padding: 0; }
  .often .check { margin-top: 0.25rem; }
  .often .field { margin-top: 0.375rem; flex: none; }
  /* Change how it works: number fields in fixed-width columns, each input on the grid's bottom line. */
  .numbers { display: grid; grid-template-columns: repeat(auto-fill, minmax(9rem, 11rem)); gap: 0.5rem 0.75rem; align-items: end; }
  .time-row { display: flex; align-items: center; flex-wrap: wrap; gap: 0.25rem 0.75rem; }
  .time-row input { width: 9rem; }
  .zone { font-size: 0.875rem; }
  .field { display: flex; flex-direction: column; gap: 0.25rem; max-width: 36rem; flex: 1 1 12rem; }
  .field label { font-size: 0.75rem; font-weight: 600; color: var(--muted); }
  .field input, .field textarea { padding: 0.5rem 0.625rem; background: var(--surface); border: 1px solid var(--field-border);
    border-radius: var(--radius-sm); color: var(--text); font: inherit; font-size: 0.875rem; min-width: 0; }
  .field input { height: 2.75rem; }
  .field textarea { resize: vertical; }
  .field input:focus-visible, .field textarea:focus-visible { outline: 2px solid var(--focus-ring); outline-offset: 2px; }
  .result { font-size: 0.8125rem; color: var(--save-ok); margin: 0.5rem 0 0; overflow-wrap: anywhere; }
  .result-err { color: var(--warn-text); }
  .facts { display: grid; grid-template-columns: minmax(8rem, 14rem) minmax(0, 1fr); gap: 0.375rem 1rem; margin: 0; font-size: 0.8125rem; }
  .facts dt { color: var(--muted); }
  .facts dd { margin: 0; min-width: 0; }
  .text { white-space: pre-line; overflow-wrap: anywhere; }
  .spend { display: grid; grid-template-columns: 3.5rem minmax(6rem, 1fr) auto; align-items: center; gap: 0.375rem 0.75rem; font-size: 0.8125rem; }
  .meter { display: block; height: 0.5rem; border-radius: 999px; background: var(--track); overflow: hidden; }
  .fill { display: block; height: 100%; border-radius: 999px; background: var(--action); }
  .fill.full { background: var(--warn-text); }
  .steps, .sessions, .journal, .refs { list-style: none; margin: 0; padding: 0; }
  .steps > li, .sessions > li, .journal > li { padding: 0.5rem 0; border-top: 1px solid var(--border); font-size: 0.8125rem; min-width: 0; }
  .steps > li:first-child, .sessions > li:first-child, .journal > li:first-child { border-top: 0; }
  .step-state { font-size: 0.75rem; color: var(--muted); }
  .step-closed .text { color: var(--muted); }
  .refs { display: flex; flex-wrap: wrap; gap: 0.25rem 0.5rem; margin-top: 0.25rem; }
  .refs code { font-family: var(--font-mono); font-size: 0.75rem; overflow-wrap: anywhere; }
  .sessions > li { display: grid; grid-template-columns: 5.5rem repeat(3, minmax(0, 1fr)); gap: 0.25rem 0.75rem; align-items: baseline; }
  .session-n { font-weight: 600; }
  .summary { grid-column: 1 / -1; }
  .summary summary { cursor: pointer; color: var(--muted); font-size: 0.75rem; border-radius: var(--radius-sm); }
  .summary p { margin: 0.25rem 0 0; }
  .journal > li.own { background: var(--info-bg); border-radius: var(--radius-sm); padding: 0.5rem 0.625rem; border-top-color: transparent; }
  .journal-head { display: flex; flex-wrap: wrap; gap: 0.25rem 0.75rem; font-size: 0.75rem; color: var(--muted); }
  .kind { font-weight: 600; color: var(--text); }
  .journal p { margin: 0.25rem 0 0; }
  form { display: flex; flex-direction: column; gap: 0.5rem; }
  /* In this column the field's row basis (12rem) would be a height: the note box takes only what it holds. */
  form .field { flex: none; }
  form .actions { margin-top: 0; }
  @media (max-width: 768px) {
    .facts { grid-template-columns: minmax(0, 1fr); gap: 0.125rem; }
    .facts dd { margin-bottom: 0.375rem; }
    .sessions > li { grid-template-columns: minmax(0, 1fr); }
    .summary summary { line-height: 2.75rem; }
    .check { min-height: 2.75rem; }
  }
</style>
