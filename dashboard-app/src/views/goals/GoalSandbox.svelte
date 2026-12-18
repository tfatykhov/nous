<script lang="ts">
  import { tick } from 'svelte';
  import { Button } from '../../lib/ui/button';
  import { routeHref } from '../../lib/router';
  import { ADD_LABEL, ALREADY_SETTING_TEXT, CANCEL_LABEL, REMOVE_LABEL, SWITCH_WORDS, confirmSentence } from '../../lib/autonomy_settings';
  import { refusalText, type GoalSandbox } from '../../lib/goals';
  import {
    NET_WORDS, SITE_PRESETS, ADD_REPOSITORY_LABEL, GOAL_CONFIRM_LABEL, HOME_WORDS, MADE_TEXT, MAKE_DONE, MAKE_LABEL, MAKE_WORDS, MERGE_LABELS, MERGE_ON_TEXT, NO_REPOSITORY_TEXT, REPOSITORY_HINT,
    SANDBOX_HOME_TEXT, SANDBOX_MERGE_TEXT, SANDBOX_OFF_DONE, SANDBOX_OFF_TEXT, SANDBOX_ON_DONE, SANDBOX_REPOSITORIES_TEXT, SANDBOX_TAB_LINK,
    homeText, makeText, sandboxFinishedText, saveGoalSandbox, typedRepository, type GoalSandboxBody,
  } from '../../lib/sandbox_settings';

  // F125: what a goal with a team has of the sandbox (its detail's `sandbox`): whether its team may use it, the home
  // network, its repositories and where it may merge, and whether its team may make repositories of its own. A change sends all of it, and what the page showed: it is refused when that has changed
  // since. The server answers a change that lets its commands do more with a sentence, which stands under the row with the
  // button that confirms it. Every sentence is a text node.
  let {
    goal,
    publicOnly = false,
    onChanged,
  }: { goal: { ref: string; sandbox: GoalSandbox }; publicOnly?: boolean; onChanged: () => Promise<void> } = $props();

  type Row = 'net' | 'allowed' | 'home' | 'repositories' | 'merge' | 'make';
  type Note = { text: string; ok: boolean };
  type Asked = { row: Row; body: GoalSandboxBody; was: GoalSandboxBody; sentence: string; done: string };

  let busy = $state<Row | null>(null);
  let asked = $state<Asked | null>(null);
  let notes = $state<Partial<Record<Row, Note>>>({});
  let draft = $state('');

  let own = $derived(goal.sandbox);
  let now = $derived<GoalSandboxBody>({
    net: own.net, allow: own.allow,
    on: own.allowed, home_open: own.home_open, repositories: own.repositories, merge: own.merge, make_repositories: own.make_repositories,
  });
  let sites = $state('');
  let names = $derived([...new Set(sites.toLowerCase().split(/[\s,]+/).filter(Boolean))]);
  let makeWord = $derived(own.make_repositories === null ? 'default' : own.make_repositories ? 'yes' : 'no');
  const MAKE_VALUE: Record<string, boolean | null> = { default: null, yes: true, no: false };
  const id = (part: string) => `goal-x.${goal.ref}.${part}`;

  // For another goal, nothing of this one's carries over.
  let shown = '';
  $effect(() => {
    if (goal.ref === shown) return;
    shown = goal.ref;
    sites = (own.allow ?? []).join('\n');
    asked = null;
    notes = {};
    draft = '';
  });

  async function focus(part: string) {
    await tick();
    document.getElementById(id(part))?.focus();
  }

  /** What the owner clicked stays checked in the page even when the change was refused or only asked about. */
  function recheck() {
    for (const part of [`net.${own.net}`, `allowed.${own.allowed ? 'on' : 'off'}`, `home.${own.home_open ? 'open' : 'closed'}`, `make.${makeWord}`]) {
      const radio = document.getElementById(id(part)) as HTMLInputElement | null;
      if (radio) radio.checked = true;
    }
  }

  async function send(row: Row, body: GoalSandboxBody, done: string, question: Asked | null = null) {
    if (busy) return;
    const ref = goal.ref;
    busy = row;
    notes = { ...notes, [row]: undefined };
    let outcome: Note | null = null;
    const was = question?.was ?? now; // with a question, what stood there when it was asked
    try {
      await saveGoalSandbox(ref, body, was, question !== null);
      outcome = { text: JSON.stringify(body) === JSON.stringify(was) ? ALREADY_SETTING_TEXT : done, ok: true };
      asked = null;
      if (row === 'repositories') draft = '';
      if (row === 'net') sites = (body.allow ?? []).join('\n');
    } catch (err) {
      const sentence = confirmSentence(err);
      if (sentence !== null) asked = { row, body, was, sentence, done };
      else {
        asked = null;
        outcome = { text: refusalText(err), ok: false };
      }
    }
    if (outcome) await onChanged();
    busy = null;
    if (goal.ref !== ref) return;
    await tick();
    recheck();
    if (outcome) {
      const at = own.allowed ? row : 'allowed'; // the other rows are not there while it is off
      notes = { ...notes, [at]: outcome };
      await focus(`n.${at}`);
    } else await focus('ask');
  }

  async function cancel() {
    const row = asked?.row;
    // Only allowing asks a question, so the one repository it was about is the one added to the merge list.
    const merged = asked?.body.merge.find((name) => !asked?.was.merge.includes(name));
    asked = null;
    await tick();
    recheck();
    if (row === 'merge' && merged && own.repositories.includes(merged)) await focus(`merge.${merged}`);
    else if (row === 'make') await focus(`make.${makeWord}`);
    else await focus(row === 'repositories' || row === 'merge' ? 'add' : `allowed.${own.allowed ? 'on' : 'off'}`);
  }

  function add() {
    const name = typedRepository(draft);
    if (name) void send('repositories', { ...now, repositories: [...own.repositories, name] }, `${name} added.`);
  }

  /** Removing a repository takes its merging away with it: merging is only allowed in a listed one. */
  function remove(name: string) {
    const without = (items: string[]) => items.filter((item) => item !== name);
    void send('repositories', { ...now, repositories: without(own.repositories), merge: without(own.merge) }, `${name} removed.`);
  }

  function toggleMerge(name: string) {
    if (own.merge.includes(name)) void send('merge', { ...now, merge: own.merge.filter((item) => item !== name) }, `${name}: merging stopped.`);
    else void send('merge', { ...now, merge: [...own.merge, name] }, `${name}: may merge.`);
  }
</script>

{#snippet after(row: Row)}
  {#if asked?.row === row}
    {@const question = asked}
    <!-- svelte-ignore a11y_no_noninteractive_element_interactions (Escape anywhere in the question cancels it) -->
    <div id={id('ask')} class="ask" role="group" aria-labelledby={id('sentence')} tabindex="-1" onkeydown={(e) => { if (e.key === 'Escape') void cancel(); }}>
      <p id={id('sentence')} class="sentence">{question.sentence}</p>
      <div class="actions">
        <Button size="sm" class="max-md:min-h-11 max-md:px-4" disabled={busy !== null}
          onclick={() => void send(row, question.body, question.done, question)}>{busy === row ? 'Saving…' : row === 'allowed' || row === 'make' ? GOAL_CONFIRM_LABEL.on : row === 'merge' ? GOAL_CONFIRM_LABEL.merge : GOAL_CONFIRM_LABEL.repository}</Button>
        <Button variant="outline" size="sm" class="max-md:min-h-11 max-md:px-4" disabled={busy !== null} onclick={() => void cancel()}>{CANCEL_LABEL}</Button>
      </div>
    </div>
  {/if}
  {#if busy === row && asked === null}<p class="line" role="status">Saving…</p>{/if}
  {#if notes[row]}
    <p class="note" class:note-err={!notes[row]?.ok} id={id(`n.${row}`)} tabindex="-1" role={notes[row]?.ok ? 'status' : 'alert'}>{notes[row]?.text}</p>
  {/if}
{/snippet}

{#snippet choice(row: 'net' | 'allowed' | 'home' | 'make', label: string, words: [string, string][], value: string, pick: (word: string) => void)}
  <span class="label">{label}</span>
  <fieldset class="choice" disabled={busy !== null}>
    <legend class="sr-only">{label}</legend>
    {#each words as [word, shownWord] (word)}
      <label class="opt opt-{word}" class:on={value === word}>
        <input type="radio" id={id(`${row}.${word}`)} name={id(row)} value={word} checked={value === word} disabled={busy !== null}
          aria-describedby={id(`d.${row}`)} onchange={() => pick(word)} />
        <span>{shownWord}</span>
      </label>
    {/each}
  </fieldset>
{/snippet}

<div data-section="goal-sandbox">
  {#if own.sites && (own.allowed || Object.keys(own.sites.reached).length || Object.keys(own.sites.refused).length)}
    <details>
      <summary>Sites in the last seven days</summary>
      {#each Object.entries(own.sites) as [kind, counts]}
        <h4>{kind === 'reached' ? 'Reached' : 'Refused'}</h4>
        {#each Object.entries(counts).sort((a, b) => b[1] - a[1]) as [site, count]}
          <p class="line">{site} ({count})</p>
        {:else}<p class="line">None recorded</p>{/each}
      {/each}
    </details>
  {/if}
  {#if !own.can_edit}
    <p class="line">{sandboxFinishedText(own)}</p>
  {:else}
    {#if !own.on}<p class="reason">{SANDBOX_OFF_TEXT} <a href={routeHref('limits', 'sandbox')}>{SANDBOX_TAB_LINK}</a></p>{/if}
    <ul class="rows">
      <li class="row">
        {@render choice('allowed', own.label, [['off', SWITCH_WORDS.off], ['on', SWITCH_WORDS.on]], own.allowed ? 'on' : 'off',
          (word) => void send('allowed', { ...now, on: word === 'on' }, word === 'on' ? SANDBOX_ON_DONE : SANDBOX_OFF_DONE))}
        <div class="more">
          {#if asked?.row !== 'allowed'}<p class="description" id={id('d.allowed')}>{own.says}</p>{/if}
          {@render after('allowed')}
        </div>
      </li>
      {#if own.allowed && own.net}
        <li class="row">
          {@render choice('net', 'Internet', Object.entries(NET_WORDS), own.net,
            (word) => void send('net', { ...now, net: word }, 'Internet setting saved.'))}
          <div class="more">
            <p class="description" id={id('d.net')}>Off also blocks Git, service calls and command relays.</p>
            {#if own.net === 'allowlist'}
              <label for={id('sites')}>Allowed sites, one per line</label>
              <textarea id={id('sites')} rows="5" bind:value={sites} disabled={busy !== null} placeholder="pypi.org"></textarea>
              <p class="line">Use *.example.org for subdomains. Check the sites your task needs after adding a preset.</p>
              <div class="actions">
                {#each Object.entries(SITE_PRESETS) as [label, entries]}
                  <Button size="sm" variant="outline" disabled={busy !== null}
                    onclick={() => sites = [...new Set([...names, ...entries])].join('\n')}>{label}</Button>
                {/each}
              </div>
              <Button size="sm" disabled={busy !== null || names.length > 200}
                onclick={() => void send('net', { ...now, allow: names }, 'Sites saved.')}>Save sites</Button>
              <span class="line">{names.length} of 200 sites</span>
            {/if}
            {@render after('net')}
          </div>
        </li>
      {/if}
      {#if own.allowed && !publicOnly}
        <li class="row">
          {@render choice('home', 'Home network', [['open', HOME_WORDS.open], ['closed', HOME_WORDS.closed]], own.home_open ? 'open' : 'closed',
            (word) => void send('home', { ...now, home_open: word === 'open' }, homeText(word)))}
          <div class="more">
            <p class="description" id={id('d.home')}>{SANDBOX_HOME_TEXT}</p>
            {@render after('home')}
          </div>
        </li>
        <li class="row">
          <span class="label" id={id('l.repositories')}>Repositories</span>
          <div class="more">
            <p class="description">{SANDBOX_REPOSITORIES_TEXT}</p>
            <p class="description">{SANDBOX_MERGE_TEXT}</p>
            {#if own.repositories.length === 0}
              <p class="line">{NO_REPOSITORY_TEXT}</p>
            {:else}
              <ul class="names" aria-labelledby={id('l.repositories')}>
                {#each own.repositories as name (name)}
                  {@const merging = own.merge.includes(name)}
                  <li class="name">
                    <span class="value">{name}{#if merging} <span class="status-pill status-pill--ok merging">{MERGE_ON_TEXT}</span>{/if}{#if own.made.includes(name)} <span class="status-pill status-pill--info merging">{MADE_TEXT}</span>{/if}</span>
                    <span class="buttons">
                      <Button variant="outline" size="sm" class="max-md:min-h-11 max-md:px-4" disabled={busy !== null} id={id(`merge.${name}`)}
                        aria-label="{merging ? MERGE_LABELS.stop : MERGE_LABELS.allow} in {name}"
                        onclick={() => toggleMerge(name)}>{merging ? MERGE_LABELS.stop : MERGE_LABELS.allow}</Button>
                      <Button variant="outline" size="sm" class="max-md:min-h-11 max-md:px-4" disabled={busy !== null} aria-label="{REMOVE_LABEL} {name}"
                        onclick={() => remove(name)}>{REMOVE_LABEL}</Button>
                    </span>
                  </li>
                {/each}
              </ul>
            {/if}
            {@render after('merge')}
            <form class="add" onsubmit={(e) => { e.preventDefault(); add(); }}>
              <label class="field-label" for={id('add')}>{ADD_REPOSITORY_LABEL}</label>
              <div class="add-line">
                <input id={id('add')} type="text" autocomplete="off" autocapitalize="off" spellcheck="false" bind:value={draft} disabled={busy !== null}
                  aria-describedby={id('add-hint')} />
                <Button type="submit" size="sm" class="max-md:min-h-11 max-md:px-4" disabled={busy !== null || !draft.trim()}>{ADD_LABEL}</Button>
              </div>
              <p class="line" id={id('add-hint')}>{REPOSITORY_HINT}</p>
            </form>
            {@render after('repositories')}
          </div>
        </li>
      {/if}
      {#if own.allowed}
        <li class="row">
          {@render choice('make', MAKE_LABEL, MAKE_WORDS, makeWord,
            (word) => void send('make', { ...now, make_repositories: MAKE_VALUE[word] }, MAKE_DONE[word]))}
          <div class="more">
            <p class="description" id={id('d.make')}>{makeText(own.account, own.make_default)}</p>
            {@render after('make')}
          </div>
        </li>
      {/if}
    </ul>
  {/if}
</div>

<style>
  textarea { display: block; width: 100%; margin-block: .5rem; padding: .5rem; }
  .actions { flex-wrap: wrap; }
  .reason { margin: 0.25rem 0 0; font-size: 0.8125rem; color: var(--warn-text); max-width: 72ch; }
  .reason a { color: var(--accent-text); }
  .rows { list-style: none; margin: 0.25rem 0 0; padding: 0; }
  /* A setting: its words at the left, its control at the right, everything else under both. */
  .row { display: grid; grid-template-columns: minmax(0, 1fr) auto; align-items: center; gap: 0.25rem 1rem; padding: 0.75rem 0;
    border-top: 1px solid var(--border); min-width: 0; }
  .row:first-child { border-top: 0; }
  .label { font-size: 0.875rem; font-weight: 600; overflow-wrap: anywhere; }
  .more { grid-column: 1 / -1; min-width: 0; }
  .description { font-size: 0.8125rem; margin: 0; max-width: 72ch; }
  .line { font-size: 0.75rem; color: var(--muted); margin: 0.25rem 0 0; max-width: 72ch; overflow-wrap: anywhere; }
  .choice { display: inline-flex; border: 0; margin: 0; padding: 2px; border-radius: var(--ctl-radius); background: var(--wash); min-width: 0; }
  .choice:disabled { opacity: 0.7; }
  .opt { position: relative; display: inline-flex; align-items: center; padding: 0.25rem 0.75rem; border-radius: var(--ctl-radius);
    font-size: 0.8125rem; color: var(--muted); cursor: pointer; white-space: nowrap;
    transition: background var(--transition), color var(--transition); }
  .choice:disabled .opt { cursor: default; }
  .opt input { position: absolute; opacity: 0; width: 1px; height: 1px; margin: 0; }
  .opt:has(input:focus-visible) { outline: 2px solid var(--focus-ring); outline-offset: 2px; }
  .opt-on.on, .opt-open.on, .opt-yes.on { background: var(--ok-bg); color: var(--ok-text); font-weight: 600; }
  .opt-off.on, .opt-closed.on, .opt-no.on, .opt-default.on { background: var(--surface); color: var(--text); font-weight: 600; box-shadow: var(--card-shadow); }
  .names { list-style: none; margin: 0.375rem 0 0; padding: 0; max-width: 28rem; }
  .name { display: flex; align-items: center; justify-content: space-between; gap: 0.75rem; padding: 0.25rem 0; min-width: 0; }
  .value { font-size: 0.875rem; min-width: 0; overflow-wrap: anywhere; }
  .merging { margin-left: 0.375rem; }
  .buttons { display: flex; gap: 0.5rem; flex-wrap: wrap; justify-content: flex-end; }
  .add { display: flex; flex-direction: column; gap: 0.25rem; margin: 0.5rem 0 0; max-width: 28rem; }
  .add .line { margin: 0; }
  .field-label { font-size: 0.75rem; font-weight: 600; color: var(--muted); }
  .add-line { display: flex; align-items: center; gap: 0.5rem; }
  .add input { flex: 1 1 auto; height: 2rem; padding: 0 0.625rem; background: var(--surface); border: 1px solid var(--field-border);
    border-radius: var(--radius-sm); color: var(--text); font: inherit; font-size: 0.875rem; min-width: 0; max-width: 100%; }
  .add input:focus-visible { outline: 2px solid var(--focus-ring); outline-offset: 2px; }
  .add input:disabled { opacity: 0.6; }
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
    .add input { height: 2.75rem; }
    .names, .add { max-width: none; }
    .name { flex-wrap: wrap; }
  }
</style>
