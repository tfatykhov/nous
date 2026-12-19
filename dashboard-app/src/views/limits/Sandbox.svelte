<script lang="ts">
  import { tick } from 'svelte';
  import { Button } from '../../lib/ui/button';
  import { makePollStore } from '../../lib/stores/registry';
  import { usePoll } from '../../lib/poll';
  import { routeHref } from '../../lib/router';
  import {
    ALREADY_SETTING_TEXT, CANCEL_LABEL, FORBIDDEN_TEXT, OFF_TEXT, OFF_TITLE, READING_TEXT,
    REFRESH_LABEL, RETRY_LABEL, SWITCH_WORDS, UNSUPPORTED_TEXT,
    changedText, confirmSentence, problemText, readGate, readStateText,
    type EntryRow,
  } from '../../lib/autonomy_settings';
  import { saveTeam } from '../../lib/team_settings';
  import {
    NET_WORDS, CONFIRM_LABELS, GOALS_LINK, GOALS_TITLE, HOME, HOME_WORDS, MODE, NO_GOALS_TEXT,
    READ_EVERY_MS, SANDBOX_SUBTITLE, SANDBOX_TITLE, SNAPSHOTS_TEXT, STATE_PILLS, STATE_WORDS,
    goalStateText, homeText, modeText, noSnapshotText, readSandbox, sandboxGoalText, sinceText,
  } from '../../lib/sandbox_settings';

  // F125: the sandbox (GET /autonomy/sandbox): one sentence about it now, the switch, the home network (each with who set
  // it last) and the goals that may use it, with what its programs say of each; a goal's own part is on its page. Turning
  // it on is refused with a sentence, which stands under its row with the button that confirms it. Every label, sentence,
  // title and name the server sends is a text node.

  const store = usePoll(makePollStore(readSandbox, READ_EVERY_MS));

  type Note = { text: string; ok: boolean };
  /** A change the server asked to confirm. `at`: the newest change of the setting when this one was begun (null: none). */
  type Asked = { key: string; value: string; sentence: string; done: string; at: number | null };

  let busy = $state<string | null>(null);
  let asked = $state<Asked | null>(null);
  let notes = $state<Record<string, Note>>({});

  let gate = $derived(readGate($store.error));
  let answer = $derived($store.data ?? null);
  let entries = $derived(answer?.entries ?? []);
  let mode = $derived(entries.find((row) => row.key === MODE));
  let net = $derived(entries.find((row) => row.key === 'box_net_default'));
  let home = $derived(entries.find((row) => row.key === HOME));
  let goals = $derived(answer?.goals ?? []);
  let readLine = $derived(readStateText($store, 'settings'));

  function note(key: string, value: Note | null) {
    const next = { ...notes };
    if (value) next[key] = value;
    else delete next[key];
    notes = next;
  }

  async function focus(id: string) {
    await tick();
    document.getElementById(id)?.focus();
  }

  /** What the owner clicked stays checked in the page even when the change was refused or only asked about. */
  function recheck() {
    for (const row of [mode, net, home]) {
      const radio = document.getElementById(`box-${row?.key}-${row?.value}`) as HTMLInputElement | null;
      if (radio) radio.checked = true;
    }
  }

  async function send(row: EntryRow, value: string, done: string, confirm = false, at: number | null = row.last_change?.id ?? null) {
    if (busy) return;
    const key = row.key;
    busy = key;
    note(key, null);
    let outcome: Note | null = null;
    try {
      const saved = await saveTeam(key, value, confirm, at);
      outcome = { text: saved.changed ? done : ALREADY_SETTING_TEXT, ok: true };
      asked = null;
    } catch (err) {
      const sentence = confirmSentence(err);
      if (sentence !== null) asked = { key, value, sentence, done, at };
      else {
        asked = null;
        outcome = { text: problemText(err, 'change'), ok: false };
      }
    }
    if (outcome) await store.refresh();
    busy = null;
    await tick();
    recheck();
    if (outcome) {
      note(key, outcome);
      await focus(`box-n.${key}`);
    } else await focus('box-ask');
  }

  function confirmed(row: EntryRow) {
    if (asked) void send(row, asked.value, asked.done, true, asked.at);
  }

  async function cancel() {
    asked = null;
    await tick();
    recheck();
    await focus(`box-${MODE}-${mode?.value}`);
  }
</script>

{#snippet after(row: EntryRow)}
  {#if row.last_change}<p class="line">{changedText(row)}</p>{/if}
  {#if asked?.key === row.key}
    <!-- svelte-ignore a11y_no_noninteractive_element_interactions (Escape anywhere in the question cancels it) -->
    <div id="box-ask" class="ask" role="group" aria-labelledby="box-sentence" tabindex="-1" onkeydown={(e) => { if (e.key === 'Escape') void cancel(); }}>
      <p id="box-sentence" class="sentence">{asked.sentence}</p>
      <div class="actions">
        <Button size="sm" class="max-md:min-h-11 max-md:px-4" disabled={busy !== null} onclick={() => confirmed(row)}>{busy === row.key ? 'Saving…' : CONFIRM_LABELS[row.key]}</Button>
        <Button variant="outline" size="sm" class="max-md:min-h-11 max-md:px-4" disabled={busy !== null} onclick={() => void cancel()}>{CANCEL_LABEL}</Button>
      </div>
    </div>
  {/if}
  {#if busy === row.key && asked === null}<p class="line" role="status">Saving…</p>{/if}
  {#if notes[row.key]}
    <p class="note" class:note-err={!notes[row.key].ok} id="box-n.{row.key}" tabindex="-1" role={notes[row.key].ok ? 'status' : 'alert'}>{notes[row.key].text}</p>
  {/if}
{/snippet}

{#snippet choice(row: EntryRow, words: Record<string, string>, done: (word: string) => string)}
  <span class="label">{row.label}</span>
  <fieldset class="choice" disabled={busy !== null}>
    <legend class="sr-only">{row.label}</legend>
    {#each row.values as word (word)}
      <label class="opt opt-{word}" class:on={row.value === word}>
        <input type="radio" id="box-{row.key}-{word}" name="box-{row.key}" value={word} checked={row.value === word} disabled={busy !== null}
          aria-describedby="box-d.{row.key}" onchange={() => void send(row, word, done(word))} />
        <span>{words[word] ?? word}</span>
      </label>
    {/each}
  </fieldset>
{/snippet}

<header class="view-head">
  <p class="subtitle">{SANDBOX_SUBTITLE}</p>
  <div class="head-right">
    <p class="read-state" class:read-failed={$store.error !== null} role="status">{readLine}</p>
    <Button variant="outline" size="lg" class="px-4 max-md:min-h-11" onclick={() => void store.refresh()} disabled={$store.loading}>{$store.loading ? READING_TEXT : $store.error ? RETRY_LABEL : REFRESH_LABEL}</Button>
  </div>
</header>

{#if gate === 'forbidden'}
  <p class="notice" role="status">{FORBIDDEN_TEXT}</p>
{:else if gate === 'unsupported'}
  <p class="notice" role="status">{UNSUPPORTED_TEXT}</p>
{:else if answer && !answer.enabled}
  <section class="notice" role="status">
    <h2>{OFF_TITLE}</h2>
    <p>{OFF_TEXT}</p>
  </section>
{:else if answer && answer.loaded === false}
  <section class="notice" role="status"><p class="unread">{answer.message}</p></section>
{:else if answer}
  <section class="card" aria-labelledby="box-title">
    <h2 id="box-title">{SANDBOX_TITLE}</h2>
    {#if answer.status}
      <p class="now" role="status">
        <span class="status-pill {STATE_PILLS[answer.status.tone]}" class:quiet={answer.status.tone === 'off'}>{STATE_WORDS[answer.status.tone]}</span>
        <span class="now-text">{sinceText(answer.status)}</span>
      </p>
    {/if}
    <ul class="rows">
      {#if mode}
        <li class="row">
          {@render choice(mode, SWITCH_WORDS, modeText)}
          <div class="more">
            <p class="description" id="box-d.{mode.key}">{mode.description}</p>
            {@render after(mode)}
          </div>
        </li>
      {/if}
      {#if net}
        <li class="row">
          {@render choice(net, NET_WORDS, () => 'Internet setting saved for new goals.')}
          <div class="more">
            <p class="description" id="box-d.{net.key}">{net.description}</p>
            {@render after(net)}
          </div>
        </li>
      {/if}
      {#if home}
        <li class="row">
          {@render choice(home, HOME_WORDS, homeText)}
          <div class="more">
            <p class="description" id="box-d.{home.key}">{home.description}</p>
            {@render after(home)}
          </div>
        </li>
      {/if}
      <li class="row">
        <span class="label" id="box-goals">{GOALS_TITLE}</span>
        <div class="more">
          {#if goals.length === 0}
            <p class="description">{NO_GOALS_TEXT} <a href={routeHref('goals')}>{GOALS_LINK}</a></p>
          {:else}
            <ul class="goals" aria-labelledby="box-goals">
              {#each goals as goal (goal.ref)}
                <li class="goal">
                  <p class="goal-name"><a href={routeHref('goals', ['g', goal.ref])}>{goal.ref}</a> <span>{goal.title}</span></p>
                  <span class="goal-state">{goalStateText(goal.state)}</span>
                  <p class="line">{sandboxGoalText(goal)}</p>
                  {#if goal.no_snapshot}<p class="line warn">{noSnapshotText(goal.no_snapshot)}</p>{/if}
                </li>
              {/each}
            </ul>
          {/if}
        </div>
      </li>
    </ul>
    <p class="line foot">{SNAPSHOTS_TEXT}</p>
  </section>
{:else if $store.error}
  <p class="read-failed" role="alert">Could not load the settings: {problemText($store.error, 'see')}</p>
{:else}
  <p class="line">Loading the settings…</p>
{/if}

<style>
  .view-head { display: flex; align-items: flex-start; justify-content: space-between; gap: 1rem; flex-wrap: wrap; }
  .head-right { display: flex; align-items: center; gap: 0.75rem; flex-wrap: wrap; }
  .subtitle { font-size: 0.8125rem; color: var(--muted); margin: 0; max-width: 72ch; }
  .read-state { font-size: 0.75rem; color: var(--muted); margin: 0; max-width: 40ch; overflow-wrap: anywhere; }
  .read-failed { font-size: 0.8125rem; color: var(--warn-text); margin: 0; }
  h2 { font-size: 0.9375rem; font-weight: 650; margin: 0 0 0.25rem; }
  .notice { padding: 0.875rem 1rem; border-radius: var(--card-radius-sm); background: var(--warn-bg); border: 1px solid var(--warn-border);
    font-size: 0.8125rem; margin: 0; }
  .notice p { margin: 0; }
  .notice .unread { font-weight: 600; }
  .card { background: var(--surface); border: var(--card-border); border-radius: var(--card-radius); box-shadow: var(--card-shadow);
    padding: 1.125rem 1.25rem; min-width: 0; }
  /* The sandbox now, before anything the owner can change. */
  .now { display: flex; align-items: baseline; gap: 0.625rem; margin: 0.375rem 0 0; min-width: 0; }
  .now .status-pill { flex: none; }
  .now .quiet { background: var(--wash); color: var(--muted); }
  .now-text { font-size: 0.875rem; max-width: 72ch; overflow-wrap: anywhere; min-width: 0; }
  .rows { list-style: none; margin: 0.75rem 0 0; padding: 0; }
  /* A setting: its words at the left, its control at the right, everything else under both. */
  .row { display: grid; grid-template-columns: minmax(0, 1fr) auto; align-items: center; gap: 0.25rem 1rem; padding: 0.875rem 0;
    border-top: 1px solid var(--border); min-width: 0; }
  .label { font-size: 0.875rem; font-weight: 600; overflow-wrap: anywhere; }
  .more { grid-column: 1 / -1; min-width: 0; }
  .description { font-size: 0.8125rem; margin: 0; max-width: 72ch; }
  .line { font-size: 0.75rem; color: var(--muted); margin: 0.25rem 0 0; max-width: 72ch; overflow-wrap: anywhere; }
  .foot { padding-top: 0.75rem; border-top: 1px solid var(--border); margin: 0; max-width: none; }
  .choice { display: inline-flex; border: 0; margin: 0; padding: 2px; border-radius: var(--ctl-radius); background: var(--wash); min-width: 0; }
  .choice:disabled { opacity: 0.7; }
  .opt { position: relative; display: inline-flex; align-items: center; padding: 0.25rem 0.75rem; border-radius: var(--ctl-radius);
    font-size: 0.8125rem; color: var(--muted); cursor: pointer; white-space: nowrap;
    transition: background var(--transition), color var(--transition); }
  .choice:disabled .opt { cursor: default; }
  .opt input { position: absolute; opacity: 0; width: 1px; height: 1px; margin: 0; }
  .opt:has(input:focus-visible) { outline: 2px solid var(--focus-ring); outline-offset: 2px; }
  .opt-on.on, .opt-open.on { background: var(--ok-bg); color: var(--ok-text); font-weight: 600; }
  .opt-off.on, .opt-closed.on { background: var(--surface); color: var(--text); font-weight: 600; box-shadow: var(--card-shadow); }
  .description a, .goal a { color: var(--accent-text); }
  .goals { list-style: none; margin: 0.25rem 0 0; padding: 0; }
  .goal { display: grid; grid-template-columns: minmax(0, 1fr) auto; align-items: baseline; gap: 0 1rem; padding: 0.5rem 0;
    border-top: 1px solid var(--border); min-width: 0; }
  .goal:first-child { border-top: 0; }
  .goal-name { margin: 0; font-size: 0.875rem; min-width: 0; overflow-wrap: anywhere; }
  .goal-name a { font-weight: 600; }
  .goal-state { font-size: 0.8125rem; color: var(--muted); }
  .goal .line { grid-column: 1 / -1; margin: 0.125rem 0 0; }
  .goal .warn { color: var(--warn-text); }
  .ask { margin: 0.5rem 0; padding: 0.75rem 0.875rem; border-radius: var(--card-radius-sm); background: var(--warn-bg);
    border: 1px solid var(--warn-border); max-width: 72ch; }
  .sentence { margin: 0; font-size: 0.8125rem; overflow-wrap: anywhere; }
  .ask:focus { outline: 2px solid var(--focus-ring); outline-offset: 2px; }
  .actions { display: flex; gap: 0.5rem; flex-wrap: wrap; margin-top: 0.625rem; }
  .note { font-size: 0.8125rem; color: var(--save-ok); margin: 0.375rem 0 0; width: fit-content; max-width: 100%; overflow-wrap: anywhere; }
  .note-err { color: var(--save-err); }
  .note:focus { outline: 2px solid var(--focus-ring); outline-offset: 2px; border-radius: var(--radius-sm); }
  @media (max-width: 768px) {
    .opt { min-height: 2.75rem; padding: 0 1rem; }
    .now { flex-direction: column; gap: 0.375rem; }
    .goal-name a { display: flex; align-items: center; width: fit-content; min-height: 2.75rem; }
  }
</style>
