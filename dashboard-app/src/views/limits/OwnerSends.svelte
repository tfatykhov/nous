<script lang="ts">
  import { tick, type Snippet } from 'svelte';
  import { Button } from '../../lib/ui/button';
  import {
    ADDRESS_REFUSED_TEXT, ADD_ADDRESS_LABEL, ADD_IT_LABEL, ADD_LABEL, ALREADY_SETTING_TEXT, CANCEL_LABEL, ENTRIES_TITLE, NO_ADDRESS_TEXT,
    REMOVE_LABEL, SWITCH_WORDS, TURN_ON_LABEL,
    changedText, confirmSentence, problemText, saveEntry, switchText, typedAddress,
    type EntriesAnswer, type EntryRow,
  } from '../../lib/autonomy_settings';

  // The owner's entries (GET /autonomy/entries): the switch for sending to the owner without asking, the owner's
  // addresses, the switch for checking a request before the owner is asked, and the three switches for
  // commitments. A change that loosens a protection is refused with a sentence; the sentence is shown under its
  // row with Turn on or Add it, and only that sends the change again as confirmed. Turning off and removing an address
  // need none. Nothing is shown while the settings are off or could not be read: the tab below says why. Labels,
  // sentences and addresses the server sends are text nodes.

  let { answer, error, refresh, commitments = false, children }: {
    answer: EntriesAnswer | null; error: unknown; refresh: () => Promise<void>; commitments?: boolean; children?: Snippet;
  } = $props();

  type Note = { text: string; ok: boolean };
  /** A change the server asked to confirm. */
  type Asked = { key: string; value: string | string[]; sentence: string; done: string };

  let busy = $state<string | null>(null);
  let asked = $state<Asked | null>(null);
  let notes = $state<Record<string, Note>>({});
  let draft = $state('');

  const commitmentKeys = ['promise_wake_mode', 'promise_reports_mode', 'promise_tidy_mode'];
  let rows = $derived(answer?.enabled && answer.loaded !== false
    ? (answer.entries ?? []).filter((row) => commitmentKeys.includes(row.key) === commitments)
    : []);

  const list = (row: EntryRow) => (Array.isArray(row.value) ? row.value : []);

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

  async function send(key: string, value: string | string[], done: string, confirm = false) {
    if (busy) return;
    busy = key;
    note(key, null);
    let outcome: Note | null = null;
    try {
      const changed = await saveEntry(key, value, confirm);
      outcome = { text: changed.changed ? done : ALREADY_SETTING_TEXT, ok: true };
      asked = null;
      if (key === 'owner_addresses') draft = '';
    } catch (err) {
      const sentence = confirmSentence(err);
      if (sentence !== null) asked = { key, value, sentence, done };
      else {
        asked = null;
        outcome = { text: problemText(err, 'change'), ok: false };
      }
    }
    if (outcome) await refresh();
    busy = null;
    await tick();
    recheck();
    if (outcome) {
      note(key, outcome);
      await focus(`ent-n.${key}`);
    } else {
      await focus('ent-ask');
    }
  }

  // The radio the owner clicked stays checked in the page even when the change was refused or only asked about.
  function recheck() {
    for (const row of rows) {
      if (row.kind !== 'switch') continue;
      const radio = document.getElementById(`ent-${row.key}-${row.value}`) as HTMLInputElement | null;
      if (radio) radio.checked = true;
    }
  }

  async function cancel() {
    const key = asked?.key;
    asked = null;
    if (key === 'owner_addresses') await focus('ent-add');
    else await focus(`ent-${key}-${rows.find((row) => row.key === key)?.value}`);
  }

  function add(row: EntryRow) {
    const address = typedAddress(draft);
    if (address) void send(row.key, [...list(row), address], `${address} added.`);
  }

  const remove = (row: EntryRow, address: string) =>
    send(row.key, list(row).filter((item) => item !== address), `${address} removed.`);
</script>

{#snippet ask(row: EntryRow)}
  {#if asked?.key === row.key}
    <!-- svelte-ignore a11y_no_noninteractive_element_interactions (Escape anywhere in the question cancels it) -->
    <div id="ent-ask" class="ask" role="group" aria-labelledby="ent-sentence" tabindex="-1" onkeydown={(e) => { if (e.key === 'Escape') void cancel(); }}>
      <p id="ent-sentence" class="sentence">{asked.sentence}</p>
      <div class="ask-actions">
        <Button size="sm" class="max-md:min-h-11 max-md:px-4" disabled={busy !== null}
          onclick={() => { if (asked) void send(asked.key, asked.value, asked.done, true); }}>{busy === row.key ? 'Saving…' : row.kind === 'switch' ? TURN_ON_LABEL : ADD_IT_LABEL}</Button>
        <Button variant="outline" size="sm" class="max-md:min-h-11 max-md:px-4" disabled={busy !== null}
          onclick={() => void cancel()}>{CANCEL_LABEL}</Button>
      </div>
    </div>
  {/if}
{/snippet}

{#snippet said(row: EntryRow)}
  {#if busy === row.key && asked === null}<p class="line" role="status">Saving…</p>{/if}
  {#if notes[row.key]}
    <p class="note" class:note-err={!notes[row.key].ok} id="ent-n.{row.key}" tabindex="-1" role={notes[row.key].ok ? 'status' : 'alert'}>{notes[row.key].text}</p>
  {/if}
{/snippet}

{#if error}
  <p class="read-error" role="alert">Could not read {commitments ? 'automatic work settings' : 'the settings for asking you'}: {problemText(error, 'see')}</p>
{:else if rows.length}
  <section class="card" aria-labelledby="ent-title">
    <h2 id="ent-title">{commitments ? 'Automatic work' : ENTRIES_TITLE}</h2>
    <ul class="rows">
      {#each rows as row (row.key)}
        <li class="row">
          {#if row.kind === 'switch'}
            <span class="label" id="ent-l.{row.key}">{row.label}</span>
            <fieldset class="choice" disabled={busy !== null}>
              <legend class="sr-only">{row.label}</legend>
              {#each row.values as word (word)}
                <label class="opt opt-{word}" class:on={row.value === word}>
                  <input type="radio" id="ent-{row.key}-{word}" name="ent-{row.key}" value={word} checked={row.value === word}
                    disabled={busy !== null} aria-describedby="ent-d.{row.key}"
                    onchange={() => void send(row.key, word, switchText(row.key, word))} />
                  <span>{SWITCH_WORDS[word] ?? word}</span>
                </label>
              {/each}
            </fieldset>
            <div class="more">
              {@render ask(row)}
              {#if row.key === 'promise_wake_mode' && row.value === 'on'}{@render children?.()}{/if}
              <p class="description" id="ent-d.{row.key}">{row.description}</p>
              <p class="line">{changedText(row)}</p>
              {@render said(row)}
            </div>
          {:else}
            <span class="label" id="ent-l.{row.key}">{row.label}</span>
            <div class="more">
              <p class="description" id="ent-d.{row.key}">{row.description}</p>
              {#if list(row).length === 0}
                <p class="line">{NO_ADDRESS_TEXT}</p>
              {:else}
                <ul class="addresses" aria-labelledby="ent-l.{row.key}">
                  {#each list(row) as address (address)}
                    <li class="address">
                      <div class="what">
                        <span class="value">{address}</span>
                        {#if row.refused_now.includes(address)}<p class="refused">{ADDRESS_REFUSED_TEXT}</p>{/if}
                      </div>
                      <Button variant="outline" size="sm" class="max-md:min-h-11 max-md:px-4" disabled={busy !== null}
                        aria-label="{REMOVE_LABEL} {address}" onclick={() => void remove(row, address)}>{REMOVE_LABEL}</Button>
                    </li>
                  {/each}
                </ul>
              {/if}
              {#if row.last_change}<p class="line">{changedText(row)}</p>{/if}
              <form class="add" onsubmit={(e) => { e.preventDefault(); add(row); }}>
                <label class="add-label" for="ent-add">{ADD_ADDRESS_LABEL}</label>
                <div class="add-line">
                  <input id="ent-add" type="text" inputmode="email" autocomplete="off" autocapitalize="off" spellcheck="false"
                    bind:value={draft} disabled={busy !== null} aria-describedby="ent-d.{row.key}" />
                  <Button type="submit" size="sm" class="max-md:min-h-11 max-md:px-4" disabled={busy !== null || !draft.trim()}>{ADD_LABEL}</Button>
                </div>
              </form>
              {@render ask(row)}
              {@render said(row)}
            </div>
          {/if}
        </li>
      {/each}
    </ul>
  </section>
{/if}

<style>
  h2 { font-size: 0.9375rem; font-weight: 650; margin: 0; }
  .read-error { font-size: 0.8125rem; color: var(--warn-text); margin: 0; overflow-wrap: anywhere; }
  .card { background: var(--surface); border: var(--card-border); border-radius: var(--card-radius); box-shadow: var(--card-shadow);
    padding: 1.125rem 1.25rem; min-width: 0; }
  .rows { list-style: none; margin: 0.25rem 0 0; padding: 0; }
  /* A setting: its words at the left, its switch at the right, everything else under both. */
  .row { display: grid; grid-template-columns: minmax(0, 1fr) auto; align-items: center; gap: 0.25rem 1rem;
    padding: 0.75rem 0; border-top: 1px solid var(--border); min-width: 0; }
  .row:first-child { border-top: 0; }
  .row:last-child { padding-bottom: 0; }
  .label { font-size: 0.875rem; font-weight: 600; overflow-wrap: anywhere; }
  .more { grid-column: 1 / -1; min-width: 0; }
  .description { font-size: 0.8125rem; margin: 0; max-width: 72ch; }
  .line { font-size: 0.75rem; color: var(--muted); margin: 0.25rem 0 0; overflow-wrap: anywhere; }
  /* The two words as one pill, as the tools below have them: On tinted green, Off the plain surface. */
  .choice { display: inline-flex; border: 0; margin: 0; padding: 2px; border-radius: var(--ctl-radius); background: var(--wash);
    min-width: 0; }
  .choice:disabled { opacity: 0.7; }
  .opt { position: relative; display: inline-flex; align-items: center; padding: 0.25rem 0.75rem; border-radius: var(--ctl-radius);
    font-size: 0.8125rem; color: var(--muted); cursor: pointer; white-space: nowrap;
    transition: background var(--transition), color var(--transition); }
  .choice:disabled .opt { cursor: default; }
  .opt input { position: absolute; opacity: 0; width: 1px; height: 1px; margin: 0; }
  .opt:has(input:focus-visible) { outline: 2px solid var(--focus-ring); outline-offset: 2px; }
  .opt-on.on { background: var(--ok-bg); color: var(--ok-text); font-weight: 600; }
  .opt-off.on { background: var(--surface); color: var(--text); font-weight: 600; box-shadow: var(--card-shadow); }
  /* The question before a change that loosens a protection. */
  .ask { margin: 0.5rem 0; padding: 0.75rem 0.875rem; border-radius: var(--card-radius-sm); background: var(--warn-bg);
    border: 1px solid var(--warn-border); max-width: 72ch; }
  .sentence { margin: 0; font-size: 0.8125rem; overflow-wrap: anywhere; }
  .ask:focus { outline: 2px solid var(--focus-ring); outline-offset: 2px; }
  .ask-actions { display: flex; gap: 0.5rem; flex-wrap: wrap; margin-top: 0.625rem; }
  .addresses { list-style: none; margin: 0.375rem 0 0; padding: 0; max-width: 28rem; }
  .address { display: flex; align-items: center; justify-content: space-between; gap: 0.75rem; padding: 0.25rem 0; min-width: 0; }
  .what { min-width: 0; }
  .value { font-size: 0.875rem; overflow-wrap: anywhere; }
  .refused { font-size: 0.75rem; color: var(--warn-text); margin: 0; }
  .add { display: flex; flex-direction: column; gap: 0.25rem; margin: 0.5rem 0 0; max-width: 28rem; }
  .add-label { font-size: 0.75rem; font-weight: 600; color: var(--muted); }
  .add-line { display: flex; align-items: center; gap: 0.5rem; }
  .add input { flex: 1 1 auto; min-width: 0; height: 2rem; padding: 0 0.625rem; background: var(--surface);
    border: 1px solid var(--field-border); border-radius: var(--radius-sm); color: var(--text); font: inherit; font-size: 0.875rem; }
  .add input:focus-visible { outline: 2px solid var(--focus-ring); outline-offset: 2px; }
  .add input:disabled { opacity: 0.6; }
  .note { font-size: 0.8125rem; color: var(--save-ok); margin: 0.5rem 0 0; width: fit-content; max-width: 100%; overflow-wrap: anywhere; }
  .note-err { color: var(--save-err); }
  .note:focus { outline: 2px solid var(--focus-ring); outline-offset: 2px; border-radius: var(--radius-sm); }
  @media (max-width: 768px) {
    .opt { min-height: 2.75rem; padding: 0 1rem; }
    .add input { height: 2.75rem; }
    .addresses, .add { max-width: none; }
  }
</style>
