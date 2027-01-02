<script lang="ts">
  import { tick, untrack } from 'svelte';
  import { Button } from '../lib/ui/button';
  import { makePollStore } from '../lib/stores/registry';
  import { usePoll } from '../lib/poll';
  import { currentSub, routeHref } from '../lib/router';
  import SubNav from '../lib/ui/SubNav.svelte';
  import Sharing from './settings/Sharing.svelte';
  import ReadAloud from './settings/ReadAloud.svelte';
  import SettingsGroup from './settings/SettingsGroup.svelte';
  import {
    FORBIDDEN_TEXT, OFF_TITLE, READING_TEXT, REFRESH_LABEL, RETRY_LABEL, SWITCH_WORDS, UNSUPPORTED_TEXT,
    problemText, readGate, readStateText,
  } from '../lib/autonomy_settings';
  import {
    KILL_SWITCH_TEXT, KILL_SWITCH_TITLE, OFF_TEXT, RESET_LABEL, STALE_TEXT, SUBTITLE,
    advancedCount, appliesText, cardRestartText, cardsOf, choiceText, groupSummary, indentOf, isChosen, isStale, parentNotes, readSettings, resetSetting, resetText, restartNote, savedText,
    saveSetting, settingRangeText, shownRows, sourceText, typedNumber, resettable, unusedText, valueText,
    type SettingChanged, type SettingRow,
  } from '../lib/settings';

  // Settings to UI: the settings the owner may change live (GET /autonomy/settings), read when the
  // screen opens and on Refresh or Retry. Each row is saved on its own and confirmed by the server: a switch when a word
  // is picked, a number on Save or Enter. Every save and reset sends the id of the setting's newest change the page
  // read; a 409 means it changed elsewhere, so the page reads again and keeps what was typed. A 200 replaces the row
  // with the server's answer until a read that started after it lands. While the server ignores saved values (the kill switch) nothing can
  // be saved; "Use the server's value" still works.
  // The rows come in cards (a link each, `#/settings/<card>`, shown when there is more than one) and, inside a card, in
  // groups that start closed. A group of 13 rows or more shows its main rows and folds the rest. What is open is kept in
  // memory for the tab, never stored. A knob sits under the switch it depends on and says when that switch is off.
  // A setting that applies after a restart shows its saved value in the control and, while that differs from the
  // value running now, says both; its group and its card count the settings waiting.

  let { commitments = false, read = null, onSaved }: {
    commitments?: boolean; read?: number | null; onSaved?: () => void;
  } = $props();

  /** Saves and resets answered so far. A read remembers the count it started at. */
  let answered = 0;
  const store = usePoll(makePollStore(async (signal) => {
    const at = answered;
    return { answer: await readSettings(signal), at };
  }, 0));

  let lastRead = untrack(() => read);
  $effect(() => {
    if (read === lastRead) return;
    lastRead = read;
    untrack(() => void store.refresh());
  });

  type Note = { text: string; ok: boolean };
  /** What was typed, by setting, until it is saved. */
  let drafts = $state<Record<string, string>>({});
  /** The sentence after a change, by setting. */
  let notes = $state<Record<string, Note>>({});
  /** Rows from the answers of saves and resets, by setting, until a read that started after them lands. */
  let fresh = $state<Record<string, SettingRow>>({});
  /** The setting whose change is in flight. */
  let busy = $state<string | null>(null);

  // A read is newer than the answers before it started; one that started before an answer came back is not.
  let readAt: number | null = null;
  $effect(() => {
    const at = $store.lastUpdated;
    if (at === readAt) return;
    readAt = at;
    untrack(() => { if ($store.data?.at === answered) fresh = {}; });
  });

  let gate = $derived(readGate($store.error));
  let answer = $derived($store.data?.answer ?? null);
  let rows = $derived((answer?.settings ?? []).filter((row) => (row.card === 'Commitments') === commitments)
    .map((row) => fresh[row.key] ?? row));
  let killed = $derived(answer?.kill_switch === true);
  let cards = $derived(cardsOf(rows));
  // The card the address names (`#/settings/<card>`), else the first one; an unknown name shows none.
  let wanted = $derived($currentSub.split('/')[0]);
  let card = $derived(wanted === '' ? cards[0] : cards.find((c) => c.id === wanted));
  /** Open groups and open advanced folds, by group id. */
  let open = $state<Record<string, boolean>>({});
  const isOpen = (id: string) => open[id] ?? id === $currentSub.split('/').join('.');
  let advancedOpen = $state<Record<string, boolean>>({});
  const toggle = (map: Record<string, boolean>, id: string) => ({ ...map, [id]: !map[id] });
  let readLine = $derived(readStateText($store, 'settings'));

  const interval = (row: SettingRow) => row.key === 'promise_watcher_interval_seconds';
  const initial = (row: SettingRow) => interval(row) ? String(Number(row.value) / 60) : String(row.value);
  const shownValue = (row: SettingRow) => drafts[row.key] ?? initial(row);
  const edited = (row: SettingRow) => drafts[row.key] !== undefined && drafts[row.key].trim() !== initial(row);

  function without<T>(map: Record<string, T>, key: string): Record<string, T> {
    const next = { ...map };
    delete next[key];
    return next;
  }

  async function change(row: SettingRow, send: () => Promise<SettingChanged>, words: (row: SettingRow, changed: boolean) => string) {
    if (busy) return;
    busy = row.key;
    notes = without(notes, row.key);
    let outcome: Note;
    try {
      const done = await send();
      fresh = { ...fresh, [row.key]: done.setting };
      answered += 1;
      onSaved?.();
      drafts = without(drafts, row.key);
      outcome = { text: words(done.setting, done.changed), ok: true };
    } catch (err) {
      if (isStale(err)) await store.refresh();
      outcome = { text: isStale(err) ? STALE_TEXT : problemText(err, 'change'), ok: false };
    }
    busy = null;
    notes = { ...notes, [row.key]: outcome };
    await tick();
    recheck();
    document.getElementById(`set-n.${row.key}`)?.focus();
  }

  // The radio the owner clicked stays checked in the page even when the change was refused.
  function recheck() {
    for (const row of rows) {
      if (row.type !== 'bool' && row.type !== 'choice') continue;
      const word = row.type === 'bool' ? (row.value ? 'on' : 'off') : (row.choices ?? []).find((w) => isChosen(row, w));
      const radio = document.getElementById(`set-${row.key}-${word}`) as HTMLInputElement | null;
      if (radio) radio.checked = true;
    }
  }

  function save(row: SettingRow) {
    const raw = shownValue(row).trim();
    const value = row.type === 'str' ? raw : typedNumber(raw);
    const stored = interval(row) && typeof value === 'number' ? Number((value * 60).toFixed(8)) : value;
    return change(row, () => saveSetting(row, stored), savedText);
  }
  const pick = (row: SettingRow, value: boolean | string) => change(row, () => saveSetting(row, value), savedText);
  const useServer = (row: SettingRow) => change(row, () => resetSetting(row), resetText);
</script>

{#snippet rowView(row: SettingRow, indent: number)}
  {@const said = notes[row.key]}
  {@const range = interval(row) ? 'From 1 to 60 minutes' : settingRangeText(row)}
  {@const waiting = [...parentNotes(row, rows), restartNote(row)].filter(Boolean)}
  {@const described = `${waiting.length > 0 ? `set-p.${row.key} ` : ''}set-d.${row.key} set-f.${row.key}${appliesText(row) ? ` set-a.${row.key}` : ''}`}
  <li class="row indent-{indent}">
    {#if row.models_page}
      <a class="label" href={routeHref('settings', 'models')}>{row.label} in Models</a>
    {:else}
    <div class="what">
      {#if row.type === 'int' || row.type === 'float' || row.type === 'str'}
        <label class="label" for="set-i.{row.key}">{row.label}</label>
      {:else}
        <span class="label" id="set-l.{row.key}">{row.label}</span>
      {/if}
      {#if range}<p class="range">{range}</p>{/if}
    </div>
    {#if row.type === 'bool'}
      <fieldset class="choice" disabled={busy !== null || killed}>
        <legend class="sr-only">{row.label}</legend>
        {#each ['off', 'on'] as word (word)}
          <label class="opt opt-{word}" class:on={row.value === (word === 'on')}>
            <input type="radio" id="set-{row.key}-{word}" name="set-{row.key}" value={word} checked={row.value === (word === 'on')}
              disabled={busy !== null || killed} aria-describedby={described}
              onchange={() => void pick(row, word === 'on')} />
            <span>{SWITCH_WORDS[word]}</span>
          </label>
        {/each}
      </fieldset>
    {:else if row.key === 'dream_model' || row.key === 'wide_choice_model'}
      <select class="value" aria-label={row.label} aria-describedby={described} value={String(row.value)}
        disabled={busy !== null || killed} onchange={(event) => void pick(row, event.currentTarget.value)}>
        {#if !row.choices?.includes(row.value)}
          <option disabled value={String(row.value)}>{row.value} (unavailable)</option>
        {/if}
        {#each row.choices ?? [] as model (String(model))}
          <option value={String(model)}>{model}</option>
        {/each}
      </select>
    {:else if row.type === 'choice'}
      <!-- shortcut: radios for every choice, a native select from 5 words; no setting has more than 3 yet. -->
      <fieldset class="choice" disabled={busy !== null || killed}>
        <legend class="sr-only">{row.label}</legend>
        {#each row.choices ?? [] as word (String(word))}
          <label class="opt" class:on={isChosen(row, word)}>
            <input type="radio" id="set-{row.key}-{word}" name="set-{row.key}" value={String(word)} checked={isChosen(row, word)}
              disabled={busy !== null || killed} aria-describedby={described}
              onchange={() => void pick(row, String(word))} />
            <span>{choiceText(String(word))}</span>
          </label>
        {/each}
      </fieldset>
    {:else if row.type === 'int' || row.type === 'float' || row.type === 'str'}
      <div class="edit" class:model={row.type === 'str'}>
        <input id="set-i.{row.key}" class="value" type="text"
          inputmode={row.type === 'str' ? 'text' : row.type === 'int' && !interval(row) ? 'numeric' : 'decimal'}
          autocomplete="off" spellcheck="false" value={shownValue(row)} oninput={(e) => { drafts = { ...drafts, [row.key]: e.currentTarget.value }; }}
          onkeydown={(e) => { if (e.key === 'Enter' && edited(row) && !killed) void save(row); }}
          aria-describedby={described} disabled={busy !== null || killed} />
        {#if row.type !== 'str'}<span class="unit">{interval(row) ? 'minutes' : row.unit}</span>{/if}
        <Button size="sm" class="max-md:min-h-11 max-md:px-4" disabled={busy !== null || killed || !edited(row)}
          aria-label="Save {row.label}" onclick={() => void save(row)}>{busy === row.key ? 'Saving…' : 'Save'}</Button>
      </div>
    {:else}
      <span class="shown">{valueText(row.value)}</span>
    {/if}
    {#if waiting.length > 0}
      <div class="waiting" id="set-p.{row.key}">{#each waiting as sentence (sentence)}<p class="source source-unused">{sentence}</p>{/each}</div>
    {/if}
    {#if row.help}<p class="help" id="set-d.{row.key}">{row.help}</p>{/if}
    <div class="source-line">
      <p class="source source-{row.source}" id="set-f.{row.key}">{sourceText(row)}</p>
      {#if appliesText(row)}<p class="source" id="set-a.{row.key}">{appliesText(row)}</p>{/if}
      {#if unusedText(row, killed)}<p class="source source-unused">{unusedText(row, killed)}</p>{/if}
      {#if resettable(row)}
        <Button variant="outline" size="sm" class="max-md:min-h-11 max-md:px-4" disabled={busy !== null}
          aria-label="{RESET_LABEL} for {row.label}" onclick={() => void useServer(row)}>{RESET_LABEL}</Button>
      {/if}
    </div>
    {#if said}
      <p class="note" class:note-err={!said.ok} id="set-n.{row.key}" tabindex="-1" role={said.ok ? 'status' : 'alert'}>{said.text}</p>
    {/if}
    {/if}
  </li>
{/snippet}

<div class="settings">
  {#if !commitments}
  <h1 class="page-h1">Settings</h1>
  <header class="view-head">
    <p class="subtitle">{SUBTITLE}</p>
    <div class="head-right">
      <p class="read-state" class:read-failed={$store.error !== null} role="status">{readLine}</p>
      <Button href={routeHref('settings', 'models')} size="lg" class="px-4 max-md:min-h-11">Choose models</Button>
      <Button variant="outline" size="lg" class="px-4 max-md:min-h-11" onclick={() => void store.refresh()} disabled={$store.loading || busy !== null}>{$store.loading ? READING_TEXT : $store.error ? RETRY_LABEL : REFRESH_LABEL}</Button>
    </div>
  </header>
  {/if}

  {#if !commitments && !gate && answer?.sharing}
    {#key answer.sharing}
      <Sharing initial={answer.sharing} />
    {/key}
  {/if}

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
    <section class="notice" role="status" aria-labelledby="set-unread">
      <p id="set-unread" class="unread">{answer.message}</p>
      <div class="notice-actions">
        <Button variant="outline" size="sm" class="max-md:min-h-11 max-md:px-4" disabled={$store.loading}
          onclick={() => void store.refresh()}>{RETRY_LABEL}</Button>
      </div>
    </section>
  {:else if answer}
    {#if killed}
      <section class="notice" role="status">
        <h2>{KILL_SWITCH_TITLE}</h2>
        <p>{KILL_SWITCH_TEXT}</p>
      </section>
    {/if}
    {#if commitments}
      <section class="card" aria-labelledby="commitment-timing">
        <h2 id="commitment-timing">Timing and classification</h2>
        <ul class="rows">
          {#each rows as row (row.key)}
            {@render rowView(row, 0)}
          {/each}
        </ul>
      </section>
    {:else}
    {#if cards.length > 1}
      <SubNav items={cards.map((c) => ({ id: c.id, label: c.label, href: routeHref('settings', c.id) }))}
        current={card?.id ?? ''} label="Settings cards" />
    {/if}
    {#if card}
      <section class="card" aria-labelledby="set-top">
        <h2 id="set-top">{card.label}</h2>
        {#if cardRestartText(card.groups.flatMap((g) => g.rows))}
          <p class="card-note" role="status">{cardRestartText(card.groups.flatMap((g) => g.rows))}</p>
        {/if}
        {#each card.groups as group (group.id)}
          {@const folded = advancedCount(group.rows)}
          <SettingsGroup id={group.id} title={group.label} summary={groupSummary(group.rows)} open={isOpen(group.id)}
            ontoggle={() => { open = { ...open, [group.id]: !isOpen(group.id) }; }}>
            <ul class="rows">
              {#each shownRows(group.rows, advancedOpen[group.id] === true) as row (row.key)}
                {@render rowView(row, indentOf(row, group.rows))}
              {/each}
            </ul>
            {#if !killed && isOpen(group.id) && group.rows.some((row) => row.key === 'companion_chat_enabled' && row.value === true)}
              <ReadAloud />
            {/if}
            {#if folded > 0}
              <div class="more">
                <Button variant="outline" size="sm" class="max-md:min-h-11 max-md:px-4" aria-expanded={advancedOpen[group.id] === true}
                  onclick={() => { advancedOpen = toggle(advancedOpen, group.id); }}>
                  {advancedOpen[group.id] === true ? 'Hide the advanced settings' : `Show the ${folded} advanced ${folded === 1 ? 'setting' : 'settings'}`}
                </Button>
              </div>
            {/if}
          </SettingsGroup>
        {/each}
      </section>
    {:else}
      <p class="hint" role="status">No settings card is named '{wanted}'. <a href={routeHref('settings')}>Back to the settings</a></p>
    {/if}
    {/if}
  {:else if $store.error}
    <p class="read-error" role="alert">Could not load the settings: {problemText($store.error, 'see')}</p>
  {:else}
    <p class="hint">Loading the settings…</p>
  {/if}
</div>

<style>
  a.label {display:inline-flex; align-items:center; min-height:2.75rem;}
  .settings { display: flex; flex-direction: column; gap: 1rem; }
  .view-head { display: flex; align-items: flex-start; justify-content: space-between; gap: 1rem; flex-wrap: wrap; }
  .head-right { display: flex; align-items: center; gap: 0.75rem; flex-wrap: wrap; }
  .subtitle { font-size: 0.8125rem; color: var(--muted); margin: 0; }
  .read-state { font-size: 0.75rem; color: var(--muted); margin: 0; max-width: 40ch; overflow-wrap: anywhere; }
  .read-failed { color: var(--warn-text); }
  h2 { font-size: 0.9375rem; font-weight: 650; margin: 0 0 0.375rem; }
  .notice { padding: 0.875rem 1rem; border-radius: var(--card-radius-sm); background: var(--warn-bg);
    border: 1px solid var(--warn-border); font-size: 0.8125rem; margin: 0; }
  .notice p { margin: 0; max-width: 80ch; }
  .notice .unread { font-weight: 600; }
  .notice-actions { margin-top: 0.625rem; }
  .read-error { font-size: 0.8125rem; color: var(--warn-text); margin: 0; overflow-wrap: anywhere; }
  .hint { font-size: 0.75rem; color: var(--muted); margin: 0; }
  .card { background: var(--surface); border: var(--card-border); border-radius: var(--card-radius); box-shadow: var(--card-shadow);
    padding: 1.125rem 1.25rem; min-width: 0; }
  .card-note { font-size: 0.8125rem; font-weight: 600; color: var(--warn-text); margin: 0 0 0.5rem; }
  .rows { list-style: none; margin: 0.5rem 0 0; padding: 0; }
  .more { margin-top: 0.75rem; }
  /* A knob sits under its switch: one level, or two, indented (one level on a phone). */
  .row.indent-1 { padding-left: 1.25rem; }
  .row.indent-2 { padding-left: 2.5rem; }
  /* A setting: its name and range at the left, its control at the right; what it does, where its value comes from
     and the result sentence under both. One column on a phone. */
  .row { display: grid; grid-template-columns: minmax(0, 1fr) auto; align-items: center; gap: 0.25rem 1rem;
    padding: 0.75rem 0; border-top: 1px solid var(--border); min-width: 0; }
  .row:first-child { border-top: 0; }
  .row:last-child { padding-bottom: 0; }
  .what { min-width: 0; }
  .label { font-size: 0.875rem; font-weight: 600; overflow-wrap: anywhere; }
  .range { font-size: 0.75rem; color: var(--muted); margin: 0.125rem 0 0; }
  /* One grid for every number, so the inputs, units and Save line up down the card. */
  .edit { display: grid; grid-template-columns: 7rem 6rem auto; align-items: center; gap: 0.5rem; }
  .value { width: 7rem; height: 2rem; padding: 0 0.5rem; background: var(--surface); border: 1px solid var(--field-border);
    border-radius: var(--radius-sm); color: var(--text); font: inherit; font-size: 0.875rem; text-align: right;
    font-variant-numeric: tabular-nums; }
  .edit.model { grid-template-columns: minmax(0, 13.5rem) auto; }
  .model .value { width: 100%; min-width: 0; }
  .value:focus-visible { outline: 2px solid var(--focus-ring); outline-offset: 2px; }
  .value:disabled { opacity: 0.6; }
  .unit { font-size: 0.75rem; color: var(--muted); line-height: 1.2; }
  .shown { font-size: 0.875rem; font-variant-numeric: tabular-nums; }
  /* Off and On as one pill, as on the Limits screen: On tinted green, Off the plain surface. */
  .choice { display: inline-flex; justify-self: end; border: 0; margin: 0; padding: 2px; border-radius: var(--ctl-radius);
    background: var(--wash); min-width: 0; }
  .choice:disabled { opacity: 0.7; }
  .opt { position: relative; display: inline-flex; align-items: center; padding: 0.25rem 0.75rem; border-radius: var(--ctl-radius);
    font-size: 0.8125rem; color: var(--muted); cursor: pointer; white-space: nowrap;
    transition: background var(--transition), color var(--transition); }
  .choice:disabled .opt { cursor: default; }
  .opt input { position: absolute; opacity: 0; width: 1px; height: 1px; margin: 0; }
  .opt:has(input:focus-visible) { outline: 2px solid var(--focus-ring); outline-offset: 2px; }
  /* The word picked of a choice with more than two words; On and Off keep their own tints below. */
  .opt.on { background: var(--surface); color: var(--text); font-weight: 600; box-shadow: var(--card-shadow); }
  .opt-on.on { background: var(--ok-bg); color: var(--ok-text); font-weight: 600; }
  .opt-off.on { background: var(--surface); color: var(--text); font-weight: 600; box-shadow: var(--card-shadow); }
  .help { grid-column: 1 / -1; font-size: 0.8125rem; margin: 0.125rem 0 0; max-width: 80ch; }
  .source-line { grid-column: 1 / -1; display: flex; align-items: center; gap: 0.75rem; flex-wrap: wrap; min-width: 0; }
  .source { font-size: 0.75rem; font-weight: 600; color: var(--muted); margin: 0; overflow-wrap: anywhere; }
  .source-here { color: var(--accent-text); }
  .source-unused { color: var(--warn-text); }
  .waiting { grid-column: 1 / -1; display: grid; gap: 0.125rem; }
  .note { grid-column: 1 / -1; font-size: 0.8125rem; color: var(--save-ok); margin: 0.25rem 0 0; width: fit-content;
    max-width: 100%; overflow-wrap: anywhere; }
  .note-err { color: var(--save-err); }
  .note:focus { outline: 2px solid var(--focus-ring); outline-offset: 2px; border-radius: var(--radius-sm); }
  @media (max-width: 768px) {
    .row.indent-2 { padding-left: 1.25rem; }
    .row { grid-template-columns: minmax(0, 1fr); }
    .choice { justify-self: start; }
    .opt { min-height: 2.75rem; padding: 0 1rem; }
    .edit { grid-template-columns: 7rem minmax(0, 1fr) auto; }
    .value { height: 2.75rem; }
  }
</style>
