<script lang="ts">
  import { tick } from 'svelte';
  import { Button } from '../../lib/ui/button';
  import GoalTargets from './GoalTargets.svelte';
  import type { GoalTarget } from '../../lib/goals';
  import GoalServer from './GoalServer.svelte';
  import { getGoal, serverBody, type ServerChoice } from '../../lib/goals';
  import GoalDeliveryRule from './GoalDeliveryRule.svelte';
  import type {DeliveryRule} from '../../lib/goals';
  import GoalTools from './GoalTools.svelte';
  import {
    CHANNEL_HINT, DRAFT_NOTE, LIMIT_LABEL, PRESET_LABEL, PRESET_NAMES, createBody, createGoal, createProblems, formatNumber, limitFields,
    commandsMostHours, commandsProblem, commandsSentence, createRefusalText, newGoalTools, presetLine, typedNumber,
    HOW_OFTEN_TEXT, ONCE_A_DAY_SESSIONS_NOTE, dailyHint, formRange, zoneWords, type CreateBody, type CreateForm, type GoalOptions,
    DONE_PLACEHOLDER, TEAM_CHECKS_LABEL, TEAM_HINT, TEAM_LABEL, TEAM_NO_COMMANDS, TEAM_NUMBERS_NOTE, TEAM_NUMBERS_TITLE,
    TEAM_REFUSES_NOTE, TEAM_START_LABEL, teamUseText, goalAction, noTeamText, refusalText, teamDraftText, teamUnknownText, teamNumbers, teamStartText,
    type NumberLimit, FILES_ACCEPT, FILES_HINT, FILES_KINDS_TEXT, attachFiles, filesFailedText, sizeText,
  } from '../../lib/goals';
  import { routeHref } from '../../lib/router';
  import {
    SANDBOX_HOME_CHECK, SANDBOX_OFF_TEXT, SANDBOX_REPOSITORIES_HINT, SANDBOX_REPOSITORIES_LABEL, SANDBOX_TAB_LINK, typedRepositories,
  } from '../../lib/sandbox_settings';
  import type { ApiAnswerError } from '../../lib/api';

  // The form that makes a draft (POST /goals). A preset's numbers come from GET /goals/options, never from here;
  // "Customise" starts from the chosen preset. The rules of a custom limit are checked before anything is sent, and
  // the server's own sentence is shown when it refuses. What was typed stays until the draft is made. With per-goal
  // tools on, the tools the goal may use without asking can be chosen here too; Create then asks once for the lot.
  // With goals that may run any command on, the owner may choose that here too: the hours from approval,
  // the server's description, and the server's sentence typed (spaces around it aside); Create stays off until then.
  // With goal pacing on, "How often should it work?" follows the sizes: as often as the size allows, or once a day from
  // a time of the server's zone; the time is sent only for once a day.
  // With teams on, the goal can be worked on with a team: its numbers as the server starts them, and Start, which
  // makes the goal and approves it in one press (`team`: the form opens with it ticked). When
  // the approval is refused the draft stands, the sentence says so, and Start is not pressed a second time. Where the
  // server has the sandbox, the team may be allowed it here, with its home network and its repositories; the sentence
  // of what that allows stands beside it, and Start is the yes.
  let {
    options,
    team = false,
    onCreated,
  }: { options: GoalOptions; team?: boolean; onCreated: (ref: string, team?: boolean) => void } = $props();

  const presets = $derived(PRESET_NAMES.filter((name) => options.presets?.[name]));
  const startLimits = () => options.presets?.small;
  const startAt = () => options.pacing?.default_at ?? '09:00';
  let form = $state<CreateForm>({
    title: '',
    objective: '',
    done_when: '',
    preset: 'small',
    custom: false,
    limits: limitFields(startLimits() ?? { total_budget: 0, day_budget: 0, deadline_days: 0, sessions_per_day: 0, min_interval_seconds: 0, jobs_per_day: 0, quiet_hours_ok: false }),
    quiet_hours_ok: startLimits()?.quiet_hours_ok ?? false,
    origin_channel: '',
    daily: false,
    daily_at: startAt(),
  });
  let chosen = $state<string[]>([]);
  /** The files to attach once the goal is made. */
  let picked = $state<File[]>([]);
  let confirmingTools = $state(false);
  let tried = $state(false);
  let sending = $state(false);
  let refused = $state<string | null>(null);
  let problems = $derived(tried ? createProblems(form, options) : []);
  const FIELDS: NumberLimit[] = ['total_budget', 'day_budget', 'deadline_days', 'sessions_per_day', 'min_interval_seconds', 'jobs_per_day'];
  /** A field's range in the form's units (the gap between sessions in minutes). */
  const rangeOf = (field: NumberLimit) => {
    const sent = options.ranges?.find((r) => r.field === field);
    return sent ? formRange(sent) : undefined;
  };

  /** Choosing a size, or opening "Customise", starts the limits from that preset. */
  function usePreset(name: string) {
    form.preset = name;
    const limits = options.presets?.[name];
    if (!limits) return;
    form.limits = limitFields(limits);
    form.quiet_hours_ok = limits.quiet_hours_ok;
  }

  /** Open the custom limits, starting from the chosen size's numbers, or go back to the size. */
  function toggleCustom() {
    if (!form.custom) usePreset(form.preset);
    form.custom = !form.custom;
  }

  const pacing = $derived(options.pacing ?? null);
  const pick = $derived(options.tools ?? null);
  const chosenRows = $derived((pick?.available ?? []).filter((o) => chosen.includes(o.tool)));

  let targets = $state<GoalTarget[]>([]);
  let server = $state<ServerChoice | null>(null);
  const cmd = $derived(options.server?.available ? null : options.commands ?? null);
  let commandsOn = $state(false);
  /** The hours a new goal starts with: a day, or less where the server allows less. */
  const startHours = () => String(Math.min(24, options.commands?.max_hours ?? 24));
  let commandsHours = $state(startHours());
  let commandsTyped = $state('');
  /** The deadline the goal would have, in days: the custom one typed, else the chosen size's. */
  const deadlineDays = $derived(
    form.custom ? typedNumber(form.limits.deadline_days) : (options.presets?.[form.preset]?.deadline_days ?? 0),
  );
  const hours = $derived(typedNumber(commandsHours));
  const most = $derived(cmd ? commandsMostHours(cmd, Number.isNaN(deadlineDays) ? 0 : deadlineDays) : 0);
  const sentence = $derived(cmd && Number.isInteger(hours) && hours >= 1 ? commandsSentence(cmd, hours) : null);
  const teams = $derived(options.team ?? null);
  const askedTeam = () => team;
  let teamTicked = $state(askedTeam());
  let keepSolo = $state(false);
  const withTeam = $derived(teams !== null && teams.off === null && teamTicked);
  const box = $derived(teams?.sandbox.installed ? teams.sandbox : null);
  let deliveryRule = $state<DeliveryRule | null>(null);
  let boxOn = $state(false);
  let boxHome = $state(true);
  let boxRepositories = $state('');
  /** The draft a Start made and could not approve. */
  let madeDraft = $state<string | null>(null);
  /** The limits the goal would have, for the sentence before Start. */
  const limitsNow = $derived(
    form.custom
      ? { deadline_days: typedNumber(form.limits.deadline_days), total_budget: typedNumber(form.limits.total_budget), day_budget: typedNumber(form.limits.day_budget) }
      : (options.presets?.[form.preset] ?? null),
  );

  const commandsWrong = $derived(
    cmd && commandsOn && !withTeam ? commandsProblem(cmd, hours, commandsTyped, most) : null,
  );

  function body(): CreateBody {
    const made: CreateBody = createBody(form);
    const tools = pick && chosen.length ? newGoalTools(chosen, pick.available) : [];
    if (tools.length) made.tools = tools;
    if (cmd && commandsOn && !withTeam) made.commands = { hours, confirm: commandsTyped };
    if (withTeam) made.team = true;
    else if (teams?.formation_available && (keepSolo || commandsOn)) made.team = false;
    if (withTeam && deliveryRule) made.delivery_rule = deliveryRule;
    if (withTeam && box && boxOn) made.sandbox = { on: true, home_open: boxHome, repositories: typedRepositories(boxRepositories) };
    return made;
  }

  async function submit(e: SubmitEvent) {
    e.preventDefault();
    tried = true;
    refused = null;
    if (sending || madeDraft || createProblems(form, options).length || commandsWrong !== null || server?.problem) return;
    if (pick && chosen.length && !confirmingTools) {
      confirmingTools = true;
      await tick();
      document.getElementById('goal-new-tools-q')?.focus();
      return;
    }
    await send();
  }

  async function send() {
    if (sending) return;
    confirmingTools = false;
    sending = true;
    const start = withTeam || !!server || targets.length > 0;
    try {
      const made = await createGoal(body());
      const failed = picked.length ? await attachFiles(made.ref, picked) : [];
      if (failed.length) {
        // The goal stands as a draft: nothing is started with a file missing, and Create is not pressed again.
        madeDraft = made.ref;
        refused = filesFailedText(made.ref, failed, start);
        await tick();
        document.getElementById('goal-new-refused')?.focus();
      } else if (start) await startIt(made.ref);
      else onCreated(made.ref);
    } catch (err) {
      refused = createRefusalText(err);
    } finally {
      sending = false;
    }
  }

  /** Approve the goal with a team that was just made. A refusal leaves the draft, and says so. */
  async function startIt(ref: string) {
    try {
      if (server || targets.length) {
        const goal = await getGoal(ref);
        if (!goal.enabled) throw new Error();
        await goalAction(ref, 'approve', {
          ...(server ? serverBody(server, goal.updated_at) : { revision: goal.updated_at }),
          ...(targets.length && { targets }),
        });
      } else await goalAction(ref, 'approve');
      onCreated(ref, true);
    } catch (err) {
      madeDraft = ref;
      const status = (err as ApiAnswerError | null)?.status ?? 0;
      const answered = status >= 400 && status < 500; // any other answer does not say that nothing was started
      refused = answered ? teamDraftText(ref, refusalText(err)) : teamUnknownText(ref);
      await tick();
      document.getElementById('goal-new-refused')?.focus();
    }
  }
</script>

<section class="card" aria-labelledby="goal-new-h">
  <h2 id="goal-new-h">New goal</h2>
  {#if !withTeam}<p class="lead">{DRAFT_NOTE}</p>{/if}
  <form onsubmit={submit} novalidate>
    <div class="field">
      <label for="goal-new-title">Title</label>
      <input id="goal-new-title" bind:value={form.title} autocomplete="off" maxlength={options.bounds?.title} disabled={sending} />
    </div>
    <div class="field">
      <label for="goal-new-objective">Objective</label>
      <textarea id="goal-new-objective" rows="3" bind:value={form.objective} maxlength={options.bounds?.objective} disabled={sending}></textarea>
    </div>
    <div class="field">
      <label for="goal-new-done">What done looks like</label>
      <textarea id="goal-new-done" rows="2" bind:value={form.done_when} maxlength={options.bounds?.done_when} disabled={sending}
        placeholder={DONE_PLACEHOLDER}></textarea>
    </div>

    <div class="files" role="group" aria-labelledby="goal-new-files-l">
      <span class="files-label" id="goal-new-files-l">Files (optional)</span>
      {#if picked.length}
        <ul class="picked">
          {#each picked as file, i (i)}
            <li>
              <span class="file-name">{file.name}</span>
              <span class="hint">{sizeText(file.size)}</span>
              <button type="button" class="disclose" disabled={sending} aria-label="Remove {file.name}"
                onclick={() => { picked = picked.filter((_, j) => j !== i); }}>Remove</button>
            </li>
          {/each}
        </ul>
      {/if}
      <div class="pick-row">
        <label class="pick">
          <input id="goal-new-files" class="sr-only" type="file" multiple accept={FILES_ACCEPT} disabled={sending}
            aria-describedby="goal-new-files-hint"
            onchange={(e) => { picked = [...picked, ...(e.currentTarget.files ?? [])]; e.currentTarget.value = ''; }} />
          Add files
        </label>
        <span class="hint">{FILES_KINDS_TEXT}</span>
      </div>
      <span class="hint" id="goal-new-files-hint">{FILES_HINT}</span>
    </div>

    {#if teams}
      <div class="team" role="group" aria-labelledby="goal-new-team-l">
        {#if teams.formation_available}
          <label id="goal-new-team-l" for="goal-new-team-mode">Who should work on this goal?</label>
          <select id="goal-new-team-mode" value={teamTicked ? 'team' : keepSolo ? 'solo' : 'auto'}
            disabled={sending || teams.off !== null} onchange={e => {
              teamTicked = e.currentTarget.value === 'team';
              keepSolo = e.currentTarget.value === 'solo';
            }}>
            <option value="auto">Let Nous form a team if needed</option>
            <option value="solo">Keep this goal solo</option>
            <option value="team">Start with a team</option>
          </select>
        {:else}
        <label class="check" id="goal-new-team-l">
          <input id="goal-new-team" type="checkbox" checked={withTeam} onchange={(e) => { teamTicked = e.currentTarget.checked; }} disabled={sending || teams.off !== null} aria-describedby="goal-new-team-d" />
          {TEAM_LABEL}
        </label>
        <span class="hint" id="goal-new-team-d">{teams.off ?? TEAM_HINT}</span>
        {/if}
        {#if withTeam}
          <div class="numbers">
            <span class="numbers-title">{TEAM_NUMBERS_TITLE}</span>
            <dl>
              {#each teamNumbers(teams.limits) as n (n.label)}<div><dt>{n.label}</dt><dd>{n.value}</dd></div>{/each}
              <div><dt>{TEAM_CHECKS_LABEL}</dt><dd>{formatNumber(teams.checks_per_day)}</dd></div>
            </dl>
            <a class="hint" href={routeHref('limits', 'team')}>{TEAM_NUMBERS_NOTE}</a>
          </div>
          {#if teams.check === 'refuse'}<p class="reason">{TEAM_REFUSES_NOTE}</p>{/if}
          {#if teams.delivery_available}<GoalDeliveryRule bind:rule={deliveryRule} />{/if}
          {#if box}
            <div class="sandbox" role="group" aria-labelledby="goal-new-sandbox-l">
              <label class="check" id="goal-new-sandbox-l">
                <input id="goal-new-sandbox" type="checkbox" bind:checked={boxOn} disabled={sending} aria-describedby="goal-new-sandbox-d" />
                {box.label}
              </label>
              <span class="hint" id="goal-new-sandbox-d">{box.says}</span>
              {#if boxOn}
                {#if !box.on}<p class="reason">{SANDBOX_OFF_TEXT} <a href={routeHref('limits', 'sandbox')}>{SANDBOX_TAB_LINK}</a></p>{/if}
                <label class="check inner">
                  <input id="goal-new-sandbox-home" type="checkbox" bind:checked={boxHome} disabled={sending} />
                  {SANDBOX_HOME_CHECK}
                </label>
                <div class="field inner">
                  <label for="goal-new-sandbox-repositories">{SANDBOX_REPOSITORIES_LABEL}</label>
                  <textarea id="goal-new-sandbox-repositories" rows="2" autocapitalize="off" spellcheck="false" bind:value={boxRepositories} disabled={sending}
                    aria-describedby="goal-new-sandbox-r"></textarea>
                  <span class="hint" id="goal-new-sandbox-r">{SANDBOX_REPOSITORIES_HINT}</span>
                </div>
              {/if}
            </div>
          {/if}
        {/if}
      </div>
    {/if}

    <fieldset class="sizes" disabled={sending || form.custom}>
      <legend>Size</legend>
      <div class="cards">
        {#each presets as name (name)}
          <label class="size" class:chosen={form.preset === name && !form.custom}>
            <input type="radio" name="goal-new-preset" id="goal-new-preset-{name}" value={name} checked={form.preset === name}
              onchange={() => usePreset(name)} />
            <span class="size-name">{PRESET_LABEL[name]}</span>
            <span class="hint">{presetLine(options.presets![name])}</span>
          </label>
        {/each}
      </div>
    </fieldset>

    <div class="custom">
      <button type="button" class="disclose" aria-expanded={form.custom} aria-controls="goal-new-limits" disabled={sending}
        onclick={toggleCustom}>{form.custom ? 'Use a size instead' : 'Customise the limits'}</button>
      {#if form.custom}
        <div class="limits" id="goal-new-limits">
          {#each FIELDS as field (field)}
            {@const range = rangeOf(field)}
            <div class="field">
              <label for="goal-new-{field}">{LIMIT_LABEL[field]}</label>
              <input id="goal-new-{field}" inputmode="numeric" autocomplete="off" bind:value={form.limits[field]}
                disabled={sending || (field === 'sessions_per_day' && form.daily)} aria-describedby="goal-new-{field}-hint" />
              {#if field === 'sessions_per_day' && form.daily}
                <span class="hint" id="goal-new-{field}-hint">{ONCE_A_DAY_SESSIONS_NOTE}</span>
              {:else if range}<span class="hint" id="goal-new-{field}-hint">{formatNumber(range.low)} to {formatNumber(range.high)}</span>{/if}
            </div>
          {/each}
          <label class="check">
            <input id="goal-new-quiet" type="checkbox" bind:checked={form.quiet_hours_ok} disabled={sending} />
            Sessions may start in quiet hours
          </label>
        </div>
      {/if}
    </div>

    {#if pacing}
      <fieldset class="often" id="goal-new-often" disabled={sending}>
        <legend>How often should it work?</legend>
        <label class="check">
          <input type="radio" name="goal-new-often" checked={!form.daily} onchange={() => { form.daily = false; }} />
          {HOW_OFTEN_TEXT.often}
        </label>
        <label class="check">
          <input type="radio" name="goal-new-often" checked={form.daily} onchange={() => { form.daily = true; }} />
          {HOW_OFTEN_TEXT.daily}
        </label>
        {#if form.daily}
          <div class="field">
            <label for="goal-new-daily-at">Time of day</label>
            <div class="time-row">
              <input id="goal-new-daily-at" type="time" bind:value={form.daily_at} aria-describedby="goal-new-daily-zone goal-new-daily-hint" />
              <span class="zone" id="goal-new-daily-zone">{zoneWords(pacing.zone)}</span>
            </div>
          </div>
          <p class="hint" id="goal-new-daily-hint">{dailyHint('create')}</p>
        {/if}
      </fieldset>
    {/if}

    {#if pick}
      <GoalTools {pick} bind:chosen disabled={sending} team={withTeam} />
    {/if}

    <GoalTargets text={[form.title, form.objective, form.done_when].join(' ')} bind:targets disabled={sending} />
    {#if options.server}
      <GoalServer options={options.server} team={withTeam} bind:choice={server} disabled={sending} />
    {/if}
    {#if cmd && withTeam}<p class="hint">{TEAM_NO_COMMANDS}</p>{/if}
    {#if cmd && !withTeam}
      <div class="commands" role="group" aria-labelledby="goal-new-commands-l">
        <label class="check" id="goal-new-commands-l">
          <input id="goal-new-commands" type="checkbox" bind:checked={commandsOn} disabled={sending}
            aria-controls="goal-new-commands-body" />
          {cmd.words.checkbox}
        </label>
        {#if commandsOn}
          <div class="commands-body" id="goal-new-commands-body">
            <p class="description" id="goal-new-commands-desc">{cmd.words.description}</p>
            <div class="field narrow">
              <label for="goal-new-hours">{cmd.words.hours}</label>
              <input id="goal-new-hours" inputmode="numeric" autocomplete="off" bind:value={commandsHours} disabled={sending}
                aria-describedby="goal-new-hours-hint" />
              <span class="hint" id="goal-new-hours-hint">1 to {most}</span>
            </div>
            <div class="field">
              <label for="goal-new-sentence">Type this sentence to allow it</label>
              {#if sentence}<p class="sentence" id="goal-new-sentence-text">{sentence}</p>{/if}
              <input id="goal-new-sentence" bind:value={commandsTyped} autocomplete="off" spellcheck="false" disabled={sending}
                aria-describedby="goal-new-sentence-text goal-new-commands-desc" />
            </div>
            {#if commandsWrong}<p class="hint" role="status">{commandsWrong}</p>{/if}
          </div>
        {/if}
      </div>
    {/if}

    <div class="field">
      <label for="goal-new-channel">Channel{options.has_default_channel ? ' (optional)' : ''}</label>
      <input id="goal-new-channel" bind:value={form.origin_channel} autocomplete="off" spellcheck="false" maxlength={options.bounds?.channel} disabled={sending}
        placeholder="telegram:<chat id>" aria-describedby="goal-new-channel-hint" />
      <span class="hint" id="goal-new-channel-hint">{CHANNEL_HINT}{options.has_default_channel ? ' Left empty, they go to the default chat.' : ''}</span>
    </div>

    {#if problems.length}
      <ul class="problems" role="alert">{#each problems as p (p)}<li>{p}</li>{/each}</ul>
    {/if}
    {#if confirmingTools && pick}
      <div class="confirm" role="group" aria-label="Confirm: the tools of the new goal">
        <p id="goal-new-tools-q" tabindex="-1">{pick.confirm}</p>
        <ul class="chosen">{#each chosenRows as row (row.tool)}<li><span class="name">{row.label}</span> {row.says}{#if withTeam}{' '}{teamUseText(row.team_use)}.{/if}</li>{/each}</ul>
        <div class="actions">
          <Button size="sm" class="max-md:min-h-11 max-md:px-4" disabled={sending || commandsWrong !== null} onclick={() => void send()}>{withTeam ? 'Yes, start' : 'Yes, create'}</Button>
          <Button variant="outline" size="sm" class="max-md:min-h-11 max-md:px-4" disabled={sending}
            onclick={() => { confirmingTools = false; }}>No</Button>
        </div>
      </div>
    {:else}
      {#if withTeam && limitsNow && !madeDraft && Object.values(limitsNow).every((n) => !Number.isNaN(n))}<p class="start">{teamStartText(limitsNow)}</p>{/if}
      {#if teamTicked && !withTeam}<p class="reason" role="status">{noTeamText(teams?.off ?? null)} <a href={routeHref('limits', 'team')}>Limits and tools, Team</a></p>{/if}
      <div class="actions">
        <Button type="submit" id="goal-new-submit" size="sm" class="max-md:min-h-11 max-md:px-4"
          disabled={sending || commandsWrong !== null || madeDraft !== null || !!server?.problem}>
          {server || targets.length ? (sending ? 'Starting…' : 'Start goal') : withTeam ? (sending ? 'Starting…' : TEAM_START_LABEL) : sending ? 'Creating…' : 'Create draft'}
        </Button>
      </div>
    {/if}
    {#if refused}<p class="result-err" id="goal-new-refused" tabindex="-1" role="alert">{refused}{#if madeDraft}{' '}<a href={routeHref('goals', ['g', madeDraft])}>Open {madeDraft}</a>{/if}</p>{/if}
  </form>
</section>

<style>
  .card { background: var(--surface); border: var(--card-border); border-radius: var(--card-radius); box-shadow: var(--card-shadow);
    padding: 1.125rem 1.25rem; margin-bottom: 1.25rem; min-width: 0; }
  h2 { font-size: 1rem; font-weight: 650; margin: 0 0 0.5rem; }
  .lead { font-size: 0.8125rem; color: var(--muted); margin: -0.25rem 0 0.875rem; }
  form { display: flex; flex-direction: column; gap: 0.875rem; }
  .field { display: flex; flex-direction: column; gap: 0.25rem; max-width: 36rem; }
  .field label, legend { font-size: 0.75rem; font-weight: 600; color: var(--muted); padding: 0; }
  .field input, .field textarea { padding: 0.5rem 0.625rem; background: var(--surface); border: 1px solid var(--field-border);
    border-radius: var(--radius-sm); color: var(--text); font: inherit; font-size: 0.875rem; min-width: 0; }
  .field input { height: 2.75rem; }
  /* A field that does not apply (sessions per day for a once-a-day goal) looks it, as disabled fields do elsewhere. */
  .field input:disabled { opacity: 0.6; cursor: not-allowed; }
  .field textarea { resize: vertical; }
  .field input:focus-visible, .field textarea:focus-visible, .size:focus-within {
    outline: 2px solid var(--focus-ring); outline-offset: 2px; }
  .hint { font-size: 0.75rem; color: var(--muted); }
  .sizes { border: 0; margin: 0; padding: 0; min-width: 0; }
  .sizes:disabled .size { opacity: 0.6; }
  .cards { display: grid; grid-template-columns: repeat(3, minmax(0, 1fr)); gap: 0.5rem; margin-top: 0.25rem; }
  .size { position: relative; display: flex; flex-direction: column; gap: 0.125rem; padding: 0.625rem 0.75rem; border: 1px solid var(--border);
    border-radius: var(--card-radius-sm); cursor: pointer; transition: background var(--transition), border-color var(--transition); }
  .size:hover { background: var(--wash); }
  .size.chosen { border-color: var(--action); background: var(--wash); }
  .size input { position: absolute; opacity: 0; pointer-events: none; }
  .size-name { font-size: 0.875rem; font-weight: 600; }
  .disclose { background: none; border: 0; padding: 0; font: inherit; font-size: 0.8125rem; color: var(--accent-text); cursor: pointer;
    border-radius: var(--radius-sm); }
  .disclose:hover { text-decoration: underline; }
  .disclose:focus-visible { outline: 2px solid var(--focus-ring); outline-offset: 2px; }
  .limits { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 0.75rem; margin-top: 0.625rem; }
  .check { display: inline-flex; align-items: center; gap: 0.5rem; font-size: 0.875rem; cursor: pointer; grid-column: 1 / -1; }
  .check input { width: 1rem; height: 1rem; }
  .problems { margin: 0; padding-left: 1.25rem; list-style: disc; font-size: 0.8125rem; color: var(--warn-text); }
  .actions { display: flex; gap: 0.5rem; flex-wrap: wrap; }
  .result-err { font-size: 0.8125rem; color: var(--warn-text); margin: 0; overflow-wrap: anywhere; }
  .confirm { padding: 0.75rem 0.875rem; border-radius: var(--card-radius-sm); background: var(--wash); font-size: 0.875rem; }
  .confirm p { margin: 0; overflow-wrap: anywhere; }
  .confirm p:focus { outline: 2px solid var(--focus-ring); outline-offset: 2px; border-radius: var(--radius-sm); }
  .confirm .actions { margin-top: 0.5rem; }
  ul.chosen { margin: 0.375rem 0 0; padding-left: 1.25rem; font-size: 0.8125rem; overflow-wrap: anywhere; }
  ul.chosen .name { font-family: var(--font-mono); font-weight: 600; }
  .commands { display: flex; flex-direction: column; gap: 0.625rem; max-width: 36rem; padding: 0.75rem 0.875rem;
    border: 1px solid var(--border); border-radius: var(--card-radius-sm); }
  .commands .check { grid-column: auto; }
  .commands-body { display: flex; flex-direction: column; gap: 0.75rem; }
  .team { display: flex; flex-direction: column; gap: 0.5rem; padding: 0.75rem 0.875rem; border: 1px solid var(--border);
    border-radius: var(--card-radius-sm); max-width: 48rem; }
  .team .check { grid-column: auto; }
  .team > .hint { margin-left: 1.5rem; }
  .sandbox { display: flex; flex-direction: column; gap: 0.375rem; padding-top: 0.5rem; border-top: 1px solid var(--border); }
  .sandbox > .hint, .sandbox > .reason { margin-left: 1.5rem; max-width: 72ch; }
  .sandbox .inner { margin-left: 1.5rem; }
  .files { display: flex; flex-direction: column; gap: 0.375rem; max-width: 36rem; }
  .files-label { font-size: 0.75rem; font-weight: 600; color: var(--muted); }
  .picked { list-style: none; margin: 0; padding: 0; }
  .picked li { display: flex; align-items: baseline; flex-wrap: wrap; gap: 0.25rem 0.75rem; padding: 0.25rem 0; font-size: 0.8125rem; }
  .file-name { font-weight: 600; overflow-wrap: anywhere; min-width: 0; }
  .pick-row { display: flex; align-items: center; flex-wrap: wrap; gap: 0.375rem 0.75rem; }
  .pick { display: inline-flex; align-items: center; height: 2rem; padding: 0 0.75rem; border: 1px solid var(--field-border);
    border-radius: var(--radius-sm); background: var(--surface); color: var(--text); font-size: 0.8125rem; font-weight: 500;
    cursor: pointer; transition: background var(--transition); }
  .pick:hover { background: var(--wash); }
  .pick:focus-within { outline: 2px solid var(--focus-ring); outline-offset: 2px; }
  .numbers-title { font-size: 0.75rem; font-weight: 600; color: var(--muted); }
  .numbers dl { display: grid; grid-template-columns: repeat(3, minmax(0, 1fr)); gap: 0.375rem 1rem; margin: 0.25rem 0; font-size: 0.8125rem; }
  .numbers dt { font-size: 0.75rem; color: var(--muted); }
  .numbers dd { margin: 0; font-weight: 600; }
  .numbers a, .result-err a, .reason a { color: var(--accent-text); }
  .result-err:focus { outline: 2px solid var(--focus-ring); outline-offset: 2px; border-radius: var(--radius-sm); }
  .reason { margin: 0; font-size: 0.8125rem; color: var(--warn-text); }
  .start { margin: 0; font-size: 0.875rem; max-width: 72ch; }
  .description { margin: 0; font-size: 0.8125rem; line-height: 1.5; color: var(--warn-text); overflow-wrap: anywhere; }
  .field.narrow { max-width: 12rem; }
  .often { display: flex; flex-direction: column; align-items: flex-start; gap: 0.25rem; border: 0; margin: 0; padding: 0;
    min-width: 0; }
  .often .check { grid-column: auto; }
  .often .field { margin-top: 0.25rem; }
  .often .hint { margin: 0; }
  .time-row { display: flex; align-items: center; flex-wrap: wrap; gap: 0.25rem 0.75rem; }
  .time-row input { width: 9rem; }
  .zone { font-size: 0.875rem; }
  .sentence { margin: 0; font-family: var(--font-mono); font-size: 0.8125rem; overflow-wrap: anywhere; }
  @media (max-width: 768px) {
    .cards, .limits { grid-template-columns: minmax(0, 1fr); }
    .numbers dl { grid-template-columns: repeat(2, minmax(0, 1fr)); }
    .size, .check, .disclose { min-height: 2.75rem; }
    .pick { height: 2.75rem; padding: 0 1rem; }
  }
</style>
