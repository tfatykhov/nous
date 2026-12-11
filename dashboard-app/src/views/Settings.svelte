<script lang="ts">
  import { tick, untrack } from 'svelte';
  import { Button } from '../lib/ui/button';
  import { makePollStore } from '../lib/stores/registry';
  import { usePoll } from '../lib/poll';
  import {
    FORBIDDEN_TEXT, OFF_TITLE, READING_TEXT, REFRESH_LABEL, RETRY_LABEL, SWITCH_WORDS, UNSUPPORTED_TEXT,
    problemText, readGate, readStateText,
  } from '../lib/autonomy_settings';
  import {
    KILL_SWITCH_TEXT, KILL_SWITCH_TITLE, LIST_TITLE, OFF_TEXT, RESET_LABEL, STALE_TEXT, SUBTITLE,
    isStale, readSettings, resetSetting, resetText, savedText, saveSetting, settingRangeText, sourceText, typedNumber,
    resettable, unusedText,
    valueText,
    type SettingChanged, type SettingRow,
  } from '../lib/settings';

  // Settings to UI, Phase 1a: the recall settings the owner may change live (GET /autonomy/settings), read when the
  // screen opens and on Refresh or Retry. Each row is saved on its own and confirmed by the server: a switch when a word
  // is picked, a number on Save or Enter. Every save and reset sends the id of the setting's newest change the page
  // read; a 409 means it changed elsewhere, so the page reads again and keeps what was typed. A 200 replaces the row
  // with the server's answer until a read that started after it lands. While the server ignores saved values (the kill switch) nothing can
  // be saved; "Use the server's value" still works.

  /** Saves and resets answered so far. A read remembers the count it started at. */
  let answered = 0;
  const store = usePoll(makePollStore(async (signal) => {
    const at = answered;
    return { answer: await readSettings(signal), at };
  }, 0));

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
  let rows = $derived((answer?.settings ?? []).map((row) => fresh[row.key] ?? row));
  let killed = $derived(answer?.kill_switch === true);
  let readLine = $derived(readStateText($store, 'settings'));

  const shownValue = (row: SettingRow) => drafts[row.key] ?? String(row.value);
  const edited = (row: SettingRow) => drafts[row.key] !== undefined && drafts[row.key].trim() !== String(row.value);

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
      if (row.type !== 'bool') continue;
      const radio = document.getElementById(`set-${row.key}-${row.value ? 'on' : 'off'}`) as HTMLInputElement | null;
      if (radio) radio.checked = true;
    }
  }

  const save = (row: SettingRow) => change(row, () => saveSetting(row, typedNumber(shownValue(row))), savedText);
  const pick = (row: SettingRow, on: boolean) => change(row, () => saveSetting(row, on), savedText);
  const useServer = (row: SettingRow) => change(row, () => resetSetting(row), resetText);
</script>

<div class="settings">
  <h1 class="page-h1">Settings</h1>
  <header class="view-head">
    <p class="subtitle">{SUBTITLE}</p>
    <div class="head-right">
      <p class="read-state" class:read-failed={$store.error !== null} role="status">{readLine}</p>
      <Button variant="outline" size="lg" class="px-4 max-md:min-h-11" onclick={() => void store.refresh()} disabled={$store.loading || busy !== null}>{$store.loading ? READING_TEXT : $store.error ? RETRY_LABEL : REFRESH_LABEL}</Button>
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
    <section class="card" aria-labelledby="set-top">
      <h2 id="set-top">{LIST_TITLE}</h2>
      <ul class="rows">
        {#each rows as row (row.key)}
          {@const said = notes[row.key]}
          {@const range = settingRangeText(row)}
          <li class="row">
            <div class="what">
              {#if row.type === 'int' || row.type === 'float'}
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
                      disabled={busy !== null || killed} aria-describedby="set-d.{row.key} set-f.{row.key}"
                      onchange={() => void pick(row, word === 'on')} />
                    <span>{SWITCH_WORDS[word]}</span>
                  </label>
                {/each}
              </fieldset>
            {:else if row.type === 'int' || row.type === 'float'}
              <div class="edit">
                <input id="set-i.{row.key}" class="value" type="text" inputmode={row.type === 'int' ? 'numeric' : 'decimal'}
                  autocomplete="off" spellcheck="false" value={shownValue(row)} oninput={(e) => { drafts = { ...drafts, [row.key]: e.currentTarget.value }; }}
                  onkeydown={(e) => { if (e.key === 'Enter' && edited(row) && !killed) void save(row); }}
                  aria-describedby="set-d.{row.key} set-f.{row.key}" disabled={busy !== null || killed} />
                <span class="unit">{row.unit}</span>
                <Button size="sm" class="max-md:min-h-11 max-md:px-4" disabled={busy !== null || killed || !edited(row)}
                  aria-label="Save {row.label}" onclick={() => void save(row)}>{busy === row.key ? 'Saving…' : 'Save'}</Button>
              </div>
            {:else}
              <!-- shortcut: no 1a setting is a choice or a text, so they are shown, not edited; the batch that brings one adds its control. -->
              <span class="shown">{valueText(row.value)}</span>
            {/if}
            {#if row.help}<p class="help" id="set-d.{row.key}">{row.help}</p>{/if}
            <div class="source-line">
              <p class="source source-{row.source}" id="set-f.{row.key}">{sourceText(row)}</p>
              {#if unusedText(row, killed)}<p class="source source-unused">{unusedText(row, killed)}</p>{/if}
              {#if resettable(row)}
                <Button variant="outline" size="sm" class="max-md:min-h-11 max-md:px-4" disabled={busy !== null}
                  aria-label="{RESET_LABEL} for {row.label}" onclick={() => void useServer(row)}>{RESET_LABEL}</Button>
              {/if}
            </div>
            {#if said}
              <p class="note" class:note-err={!said.ok} id="set-n.{row.key}" tabindex="-1" role={said.ok ? 'status' : 'alert'}>{said.text}</p>
            {/if}
          </li>
        {/each}
      </ul>
    </section>
  {:else if $store.error}
    <p class="read-error" role="alert">Could not load the settings: {problemText($store.error, 'see')}</p>
  {:else}
    <p class="hint">Loading the settings…</p>
  {/if}
</div>

<style>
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
  .rows { list-style: none; margin: 0.5rem 0 0; padding: 0; }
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
  .opt-on.on { background: var(--ok-bg); color: var(--ok-text); font-weight: 600; }
  .opt-off.on { background: var(--surface); color: var(--text); font-weight: 600; box-shadow: var(--card-shadow); }
  .help { grid-column: 1 / -1; font-size: 0.8125rem; margin: 0.125rem 0 0; max-width: 80ch; }
  .source-line { grid-column: 1 / -1; display: flex; align-items: center; gap: 0.75rem; flex-wrap: wrap; min-width: 0; }
  .source { font-size: 0.75rem; font-weight: 600; color: var(--muted); margin: 0; overflow-wrap: anywhere; }
  .source-here { color: var(--accent-text); }
  .source-unused { color: var(--warn-text); }
  .note { grid-column: 1 / -1; font-size: 0.8125rem; color: var(--save-ok); margin: 0.25rem 0 0; width: fit-content;
    max-width: 100%; overflow-wrap: anywhere; }
  .note-err { color: var(--save-err); }
  .note:focus { outline: 2px solid var(--focus-ring); outline-offset: 2px; border-radius: var(--radius-sm); }
  @media (max-width: 768px) {
    .row { grid-template-columns: minmax(0, 1fr); }
    .choice { justify-self: start; }
    .opt { min-height: 2.75rem; padding: 0 1rem; }
    .edit { grid-template-columns: 7rem minmax(0, 1fr) auto; }
    .value { height: 2.75rem; }
  }
</style>
