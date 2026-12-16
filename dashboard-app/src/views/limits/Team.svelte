<script lang="ts">
  import { tick } from 'svelte';
  import { Button } from '../../lib/ui/button';
  import LimitsTab from './LimitsTab.svelte';
  import { TEAM_TOOLS_NOTE } from '../../lib/goals';
  import { makePollStore } from '../../lib/stores/registry';
  import { usePoll } from '../../lib/poll';
  import {
    ALREADY_SETTING_TEXT, CANCEL_LABEL, FORBIDDEN_TEXT, LOG_TITLE, NO_CHANGES_TEXT, OFF_TEXT, OFF_TITLE, READING_TEXT,
    REFRESH_LABEL, REMOVE_LABEL, RETRY_LABEL, SWITCH_WORDS, UNSUPPORTED_TEXT,
    changedText, confirmSentence, problemText, readGate, readLog, readStateText,
    type EntryRow, type LogAnswer,
  } from '../../lib/autonomy_settings';
  import {
    ADD_MODEL_LABEL, AUTO_FINISH, MAKE_REPOSITORIES, SHARED_OUT, NAME_LISTS, CHECK, CHECK_KEPT_TEXT, CHECK_MODEL, FILE_MODEL, CHECK_TRY_TEXT, CHECK_WORDS, COORDINATOR, COORDINATOR_TITLE, ROLES_NEEDED_TEXT, TOOL_USE_TITLE,
    checksText, coordinatorText, DEFAULT_MODELS_LABEL, DEFAULT_MODELS_TEXT, DEFAULT_SETS_LABEL, FORMATION, RESOURCES, HARDENING_OFF_TEXT, KEEP_LABEL, MODE, MODELS,
    MODELS_TITLE, NEW_SET_LABEL, NO_ROLES_TEXT, NO_TEXT, PICK_TEXT, READ_AGAIN_LABEL, ROLES, ROLES_MOVED_TEXT, ROLES_TITLE, SAVED_TEXT, SEARCH_AT,
    SERVER_MODEL_TEXT, SETS, SETS_TITLE, SET_NAME_HINT, SET_NAME_LABEL, TEAM_SUBTITLE, TEAM_TITLE, TOOL_SIDES,
    UNDONE_TEXT, UNDO_LABEL, TYPES, TYPES_TITLE, NEW_TYPE_LABEL, TYPE_NAME_HINT, ABOUT_LABEL, FROM_SET_LABEL, NO_ROLE_TEXT, ANY_MODEL_TEXT,
    SANDBOX_NEEDED_TEXT, BUILT_IN_TEXT, EDITED_TEXT, HIDDEN_TEXT, BACK_LABEL, SHOW_LABEL,
    ACTIVATE, ACTIVATE_CONFIRM_LABEL, ACTIVATE_KEPT_TEXT, BLOCKED_WHY_LABEL, ACTIVATE_LABEL, ACTIVATE_TEXT, ACTIVATE_TITLE, REVIEW, REVIEW_MODEL,
    activateReview, activateSentence, activatedText, mayActivate, readReviewStatus, reviewModelWords, reviewOnWords, reviewStatusText, type ReviewStatus,
    clashText, diffLines, modeText, modelsInUse, modelsMovedText, needsSandbox, readRole, readTeam, resetTeam, roleState, roleText, rolesSorted,
    saveTeam, setMovedText, setNameProblem, teamChangeLine, typeNameProblem, toolWords, undoChange, versionState,
    type MemberType, type MemberTypes, type RoleRow, type ToolChoice, type RoleText, type Roles, type TeamAnswer, type TeamRow, type TeamValue, type ToolSets,
  } from '../../lib/team_settings';

  // F123: what a task may be given (GET /autonomy/team): the switch, the models, the tool sets and the roles, each with
  // who set it last and an undo of that change, and the last changes of them. A change that loosens a protection is
  // refused with a sentence; the sentence stands under its row with the button that confirms it. A set is edited in
  // place and saved whole; its tools are picked from three groups, so a set that would mix two of them says so before it
  // is saved. A role's text, or what changed in it, is shown where it is approved. Every label, name and text the server
  // sends is a text node.

  type Page = { team: TeamAnswer; log: LogAnswer | null; status: ReviewStatus | null };
  const store = usePoll(
    makePollStore<Page>(async (signal) => {
      const team = await readTeam(signal);
      const log = team.enabled && team.loaded !== false ? await readLog('team', signal) : null;
      // Read only when the review row is shown; a failed read is said under it, not as the page's error.
      const status = team.entries?.some((e) => e.key === REVIEW) ? await readReviewStatus(signal).catch(() => null) : null;
      return { team, log, status };
    }, 0),
  );

  type Note = { text: string; ok: boolean };
  /** A change the server asked to confirm, where it is asked, and the button that sends it again. */
  type Asked = { where: string; sentence: string; label: string; send: () => Promise<unknown>; done: string };

  let busy = $state<string | null>(null);
  let asked = $state<Asked | null>(null);
  let notes = $state<Record<string, Note>>({});
  /** The newest change of a setting (null: none) as the page showed it when a draft was begun: what its save sends. */
  type At = number | null;
  let picked = $state<{ id: string; at: At }>({ id: '', at: null });
  let search = $state('');
  /** The set in edit: its name (null: a new one), what it would hold, and what it held when the edit was begun. */
  let editing = $state<{ name: string | null; tools: string[]; base: string[]; at: At } | null>(null);
  let newName = $state('');
  /** The role whose text is open, its text once read, and the change of the roles it was opened at. */
  let open = $state<string | null>(null);
  let texts = $state<Record<string, RoleText>>({});
  let openedAt = $state<At>(null);
  /** The number of the last read of a role's text: an earlier one that answers later changes nothing. */
  let reading = 0;

  let gate = $derived(readGate($store.error));
  let answer = $derived($store.data?.team ?? null);
  let entries = $derived(answer?.entries ?? []);
  let mode = $derived(entries.find((e) => e.key === MODE));
  let modelsRow = $derived(entries.find((e) => e.key === MODELS));
  let setsRow = $derived(entries.find((e) => e.key === SETS));
  let rolesRow = $derived(entries.find((e) => e.key === ROLES));
  let typesRow = $derived(entries.find((e) => e.key === TYPES));
  let coordinator = $derived(entries.find((e) => e.key === COORDINATOR));
  let resources = $derived(entries.find((e) => e.key === RESOURCES));
  let formation = $derived(entries.find((e) => e.key === FORMATION));
  let autoFinish = $derived(entries.find((e) => e.key === AUTO_FINISH));
  let makeRepositories = $derived(entries.find((e) => e.key === MAKE_REPOSITORIES));
  let sharedOut = $derived(entries.find((e) => e.key === SHARED_OUT));
  let review = $derived(entries.find((e) => e.key === REVIEW));
  let reviewModel = $derived(entries.find((e) => e.key === REVIEW_MODEL));
  let reviewModels = $derived([...new Set([...(reviewModel?.values ?? []), String(reviewModel?.value ?? '')])].filter(Boolean));
  /** What is typed in the add field of each list edited one name at a time, by its key. */
  let drafts = $state<Record<string, string>>({});
  let check = $derived(entries.find((e) => e.key === CHECK));
  let checkModel = $derived(entries.find((e) => e.key === CHECK_MODEL));
  // The server's model stays in the list when it is not offered any more.
  let checkModels = $derived([...new Set([...(checkModel?.values ?? []), String(checkModel?.value ?? '')])].filter(Boolean));
  let fileModel = $derived(entries.find((e) => e.key === FILE_MODEL));
  let fileModels = $derived([...new Set([...(fileModel?.values ?? []), String(fileModel?.value ?? '')])].filter(Boolean));
  let checked = $derived(checksText(answer?.checks));
  let models = $derived(answer?.models ?? []);
  let tools = $derived(answer?.tools ?? []);
  let inUse = $derived(modelsInUse(modelsRow, models));
  let offered = $derived(models.filter((m) => !inUse.includes(m.id)));
  let sets = $derived((setsRow?.value ?? {}) as ToolSets);
  // A set that was removed while it is in edit keeps its row, so its draft stays on the screen.
  let setNames = $derived([...new Set([...Object.keys(sets), ...(editing?.name ? [editing.name] : [])])].sort());
  let approved = $derived((rolesRow?.value ?? {}) as Roles);
  /** The owner's changes as saved, the types that come with Nous, and the two together as tasks get them. */
  let saved = $derived((typesRow?.value ?? {}) as MemberTypes);
  let builtin = $derived(answer?.builtin_types ?? {});
  let types = $derived(Object.fromEntries(Object.entries({ ...builtin, ...saved }).filter(([, t]) => t !== null)) as Record<string, MemberType>);
  let memberTools = $derived(tools.filter((t) => t.member));
  /** The type in edit: its name (null: a new one), its draft, and the change of the types it was begun at. */
  let typing = $state<{ name: string | null; draft: MemberType; at: At } | null>(null);
  let typeName = $state('');
  let typeClash = $derived(typing ? clashText(typing.draft.tools, tools, 'type') : null);
  // A renamed type's new name is checked as a new one's; its old one is free.
  let typeProblem = $derived(typing && typeName && typeName !== typing.name ? typeNameProblem(typeName, { ...builtin, ...saved }) : null);
  // A type that was removed while it is in edit keeps its row, so its draft stays on the screen. A hidden built-in has
  // a row too, to show it again.
  let typeNames = $derived([...new Set([...Object.keys(builtin), ...Object.keys(saved), ...(typing?.name ? [typing.name] : [])])].sort());
  let typesMoved = $derived(typing !== null && typing.at !== newest(typesRow));
  // A type names its role by name: one approved that can be used now. A saved one that cannot stays shown; the server says why on save.
  let roleChoices = $derived([...new Set(skills.filter((s) => roleState(s) !== 'none' && roleState(s) !== 'broken').map((s) => s.name))]);
  let typeModels = $derived(inUse.filter((id) => id.startsWith('claude-')));
  let skippedTypes = $derived(answer?.skipped_types ?? {});
  let skills = $derived(rolesSorted(answer?.roles ?? []));
  let skipped = $derived(answer?.skipped_sets ?? {});
  let shown = $derived(skills.filter((s) => !search.trim() || `${s.name} ${s.description}`.toLowerCase().includes(search.trim().toLowerCase())));
  let changes = $derived($store.data?.log?.changes ?? []);
  let readLine = $derived(readStateText($store, 'settings'));
  let clash = $derived(editing ? clashText(editing.tools, tools) : null);
  let nameProblem = $derived(editing?.name === null && newName ? setNameProblem(newName, sets) : null);
  const newest = (row: TeamRow | undefined): At => row?.last_change?.id ?? null;
  let setsMoved = $derived(editing !== null && editing.at !== newest(setsRow));
  let modelsMoved = $derived(picked.id !== '' && picked.at !== newest(modelsRow));
  let rolesMoved = $derived(open !== null && texts[open] !== undefined && openedAt !== newest(rolesRow));
  // The words on a newer change stay as they are while a change is on its way: the page is read again before its draft
  // is closed. A pick that is in the list now has nothing to keep.
  let told = $state({ sets: false, models: false, roles: false });
  $effect.pre(() => {
    if (busy !== null) return;
    if (modelsRow && picked.id && !offered.some((m) => m.id === picked.id)) picked = { id: '', at: null };
    told = { sets: setsMoved, models: modelsMoved, roles: rolesMoved };
  });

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

  /** Send a change; a refusal that asks to confirm opens the question at `where` with `label` as its button. `close`
   *  closes the draft once its change is made and the page is read again. */
  async function change(
    where: string, send: (confirm: boolean) => Promise<{ changed: boolean }>, done: string, label: string, confirm = false, close = () => {},
  ): Promise<void> {
    if (busy) return;
    busy = where;
    note(where, null);
    let outcome: Note | null = null;
    let ok = false;
    try {
      const changed = await send(confirm);
      outcome = { text: changed.changed ? done : ALREADY_SETTING_TEXT, ok: true };
      asked = null;
      ok = true;
    } catch (err) {
      const sentence = confirmSentence(err);
      if (sentence !== null) asked = { where, sentence, label, done, send: () => change(where, send, done, label, true, close) };
      else {
        asked = null;
        outcome = { text: problemText(err, 'change'), ok: false };
      }
    }
    if (outcome) await store.refresh();
    if (ok) close();
    busy = null;
    await tick();
    // The radio the owner clicked stays checked in the page even when the change was refused.
    for (const [name, row] of [['mode', mode], ['coordinator', coordinator], ['formation', formation], ['resources', resources], ['check', check], ['auto-finish', autoFinish], ['shared-out', sharedOut], ['make-repositories', makeRepositories], ['review', review]] as const) {
      const radio = document.getElementById(`team-${name}-${row?.value}`) as HTMLInputElement | null;
      if (radio) radio.checked = true;
    }
    for (const [id, row] of [['team-check-model', checkModel], ['team-file-model', fileModel], ['team-review-model', reviewModel]] as const) {
      const select = document.getElementById(id) as HTMLSelectElement | null;
      if (select && row) select.value = String(row.value);
    }
    if (outcome) {
      note(where, outcome);
      await focus(`team-n.${where}`);
    } else await focus('team-ask');
  }

  /** Save a value made from the page as it was at `at`: by default as it is shown, for a change made in one act. A save
   *  from an older page is refused. */
  const save = (
    where: string, key: string, value: TeamValue, done: string, label = 'Save', at: At = newest(entries.find((e) => e.key === key)), close = () => {},
  ) => change(where, (confirm) => saveTeam(key, value, confirm, at), done, label, false, close);
  const undo = (row: TeamRow) => {
    const id = row.last_change?.id;
    if (id !== undefined) void change(row.key, (confirm) => undoChange(id, confirm), UNDONE_TEXT, UNDO_LABEL);
  };
  /** Ask the owner to confirm the request with the policy that will then hold, then send it once. */
  function askActivate() {
    note(ACTIVATE, null);
    asked = { where: ACTIVATE, sentence: activateSentence(review?.value, reviewModel?.value), label: ACTIVATE_CONFIRM_LABEL, done: '', send: requestActivation };
    void focus('team-ask');
  }
  async function requestActivation() {
    if (busy) return;
    busy = ACTIVATE;
    try {
      await activateReview();
      note(ACTIVATE, { text: ACTIVATE_KEPT_TEXT, ok: true });
      await store.refresh();
    } catch (err) {
      note(ACTIVATE, { text: problemText(err, 'change'), ok: false });
    }
    asked = null;
    busy = null;
    await tick();
    await focus(`team-n.${ACTIVATE}`);
  }
  async function cancelAsk() {
    const where = asked?.where;
    asked = null;
    if (where) await focus(document.getElementById(`team-b.${where}`) ? `team-b.${where}` : `team-s.${where}`);
  }

  // ---- models
  async function addModel() {
    const { id, at } = picked;
    if (id) await save(MODELS, MODELS, [...inUse, id], `${id} added.`, 'Save', at, () => { picked = { id: '', at: null }; });
  }

  // ---- sets
  async function edit(name: string | null) {
    // Only tools that can be picked: one the server no longer lists could not be taken out here.
    const base = name === null ? [] : sets[name];
    editing = { name, tools: base.filter((tool) => tools.some((t) => t.name === tool)), base, at: newest(setsRow) };
    newName = '';
    note(SETS, null);
    await focus(name === null ? 'team-set-name' : 'team-set-first');
  }
  function toggle(name: string) {
    if (!editing) return;
    const has = editing.tools.includes(name);
    editing = { ...editing, tools: has ? editing.tools.filter((t) => t !== name) : [...editing.tools, name] };
  }
  async function closeEdit() {
    const name = editing?.name;
    editing = null;
    await tick();
    await focus(name && document.getElementById(`team-set.${name}`) ? `team-set.${name}` : 'team-new-set');
  }
  async function saveSet() {
    if (!editing) return;
    const name = editing.name ?? newName.trim();
    await save(SETS, SETS, { ...sets, [name]: [...editing.tools].sort() }, `The set ${name} is saved.`, 'Save', editing.at, () => { editing = null; });
  }
  async function removeSet(name: string) {
    const next = { ...sets };
    delete next[name];
    await save(SETS, SETS, next, `The set ${name} is removed.`, 'Save', editing?.at, () => { editing = null; });
  }

  /** Take up the sets as they are now, with the draft kept: the next save sends it over them. */
  async function keepSet() {
    if (editing) editing = { ...editing, base: editing.name === null ? [] : (sets[editing.name] ?? []), at: newest(setsRow) };
    note(SETS, null);
    await tick();
    const ready = document.querySelector('#team-set-save:not(:disabled)');
    await focus(ready ? 'team-set-save' : editing?.name === null ? 'team-set-name' : 'team-set-first');
  }
  async function keepModel() {
    picked = { ...picked, at: newest(modelsRow) };
    note(MODELS, null);
    await focus('team-model');
  }

  // ---- member types
  async function editType(name: string | null) {
    const was = (name === null ? null : types[name]) ?? { about: '', tools: [] };
    typing = { name, draft: { ...was, role: was.role ?? '', model: was.model ?? '', tools: was.tools.filter((tool) => memberTools.some((t) => t.name === tool)) }, at: newest(typesRow) };
    typeName = name ?? '';
    note(TYPES, null);
    await focus(name === null ? 'team-type-name' : 'team-type-about');
  }
  function toggleType(name: string) {
    if (!typing) return;
    const has = typing.draft.tools.includes(name);
    typing = { ...typing, draft: { ...typing.draft, tools: has ? typing.draft.tools.filter((t) => t !== name) : [...typing.draft.tools, name] } };
  }
  async function closeType() {
    const name = typing?.name;
    typing = null;
    await tick();
    await focus(name && document.getElementById(`team-type.${name}`) ? `team-type.${name}` : 'team-new-type');
  }
  async function saveType() {
    if (!typing) return;
    const name = typeName.trim();
    const was = typing.name;
    const { about, tools: picked, role, model } = typing.draft;
    const value: MemberType = { about: about.trim().split(/\s+/).join(' '), tools: [...picked].sort(), ...(role ? { role } : {}), ...(model ? { model } : {}) };
    const next: MemberTypes = { ...saved };
    if (was !== null) delete next[was];
    // A built-in saved as it comes is no change: keeping its key would stop a later version's update of it.
    const asBuilt = Object.hasOwn(builtin, name) && JSON.stringify(value) === JSON.stringify({ ...builtin[name], tools: [...builtin[name].tools].sort() });
    if (!asBuilt) next[name] = value;
    const done = was !== null && was !== name ? `The type ${was} is now ${name}.` : `The type ${name} is saved.`;
    await save(TYPES, TYPES, next, done, 'Save', typing.at, () => { typing = null; });
  }
  /** Take up the types as they are now, with the draft kept: the next save sends it over them. */
  function keepType() {
    if (typing) typing = { ...typing, at: newest(typesRow) };
    note(TYPES, null);
  }
  /** Remove the owner's own type, or hide a built-in one (null). */
  async function removeType(name: string) {
    const next = { ...saved };
    const hide = Object.hasOwn(builtin, name);
    if (hide) next[name] = null;
    else delete next[name];
    await save(TYPES, TYPES, next, `The type ${name} is ${hide ? 'hidden' : 'removed'}.`, 'Save', typing?.at, () => { typing = null; });
  }
  /** Drop the owner's change of a built-in type: back as it comes with Nous, shown again if it was hidden. */
  async function builtAgain(name: string, done: string) {
    const next = { ...saved };
    delete next[name];
    await save(TYPES, TYPES, next, done);
  }

  // ---- roles
  async function show(role: RoleRow) {
    if (open === role.id) {
      open = null;
      return;
    }
    open = role.id;
    const { [role.id]: _, ...others } = texts;
    texts = others;
    await readText(role.id);
  }
  async function readText(id: string) {
    const at = newest(rolesRow);
    const nth = ++reading;
    const late = () => nth !== reading || open !== id;
    note(id, null);
    try {
      const text = await readRole(id);
      if (late()) return;
      texts = { ...texts, [id]: text };
      openedAt = at;
    } catch (err) {
      if (late()) return;
      open = null;
      note(id, { text: problemText(err, 'see'), ok: false });
    }
    await focus(`team-text.${id}`);
  }
  /** Approve the version whose text is on the screen: the owner has read it, so nothing more is asked. */
  async function approve(text: RoleText) {
    const value = { ...approved, [text.id]: text.version };
    const at = openedAt;
    const done = `${text.name} is a role at version ${text.version}.`;
    await change(text.id, () => saveTeam(ROLES, value, true, at), done, 'Approve', false, () => { open = null; });
  }
  async function stop(role: RoleRow) {
    const value = { ...approved };
    delete value[role.id];
    await save(role.id, ROLES, value, `${role.name} is not a role any more.`, 'Stop using', undefined, () => { open = null; });
  }
</script>

{#snippet ask(where: string)}
  {#if asked?.where === where}
    <!-- svelte-ignore a11y_no_noninteractive_element_interactions (Escape anywhere in the question cancels it) -->
    <div id="team-ask" class="ask" role="group" aria-labelledby="team-sentence" tabindex="-1" onkeydown={(e) => { if (e.key === 'Escape') void cancelAsk(); }}>
      <p id="team-sentence" class="sentence">{asked.sentence}</p>
      <div class="actions">
        <Button size="sm" class="max-md:min-h-11 max-md:px-4" disabled={busy !== null} onclick={() => void asked?.send()}>{busy === where ? 'Saving…' : asked.label}</Button>
        <Button variant="outline" size="sm" class="max-md:min-h-11 max-md:px-4" disabled={busy !== null} onclick={() => void cancelAsk()}>{CANCEL_LABEL}</Button>
      </div>
    </div>
  {/if}
{/snippet}

{#snippet said(where: string)}
  {#if busy === where && asked === null}<p class="line" role="status">Saving…</p>{/if}
  {#if notes[where]}
    <p class="note" class:note-err={!notes[where].ok} id="team-n.{where}" tabindex="-1" role={notes[where].ok ? 'status' : 'alert'}>{notes[where].text}</p>
  {/if}
{/snippet}

{#snippet moved(words: string, label: string, act: () => void)}
  <div class="ask moved" role="alert">
    <p class="sentence">{words}</p>
    <div class="actions">
      <Button type="button" variant="outline" size="sm" class="max-md:min-h-11 max-md:px-4" disabled={busy !== null} onclick={act}>{label}</Button>
    </div>
  </div>
{/snippet}

{#snippet onOff(row: TeamRow, name: string)}
  <section class="card" aria-labelledby="team-{name}">
    <h2 id="team-{name}">{row.label}</h2>
    <fieldset class="choice" disabled={busy !== null}>
      <legend class="sr-only">{row.label}</legend>
      {#each row.values ?? [] as word (word)}
        <label class="opt opt-{word}" class:on={row.value === word}>
          <input type="radio" id="team-{name}-{word}" name="team-{name}" value={word} checked={row.value === word}
            aria-describedby="team-{name}-d" onchange={() => void save(row.key, row.key, word, SAVED_TEXT, 'Turn on')} />
          <span>{SWITCH_WORDS[word] ?? word}</span>
        </label>
      {/each}
    </fieldset>
    <p class="description" id="team-{name}-d">{row.description}</p>
    <p class="line">{row.applies}</p>
    {@render changed(row)}
  </section>
{/snippet}

{#snippet nameList(row: TeamRow, list: (typeof NAME_LISTS)[number])}
  {@const names = ((row.value ?? []) as string[]).map(String)}
  {@const draft = (drafts[row.key] ?? '').trim()}
  <section class="card" aria-labelledby="team-{list.id}">
    <h2 id="team-{list.id}">{row.label}</h2>
    <p class="description">{row.description}</p>
    {#if names.length}
      <ul class="rows" aria-labelledby="team-{list.id}">
        {#each names as name (name)}
          <li class="row">
            <div class="what"><span class="value">{name}</span></div>
            <Button variant="outline" size="sm" class="max-md:min-h-11 max-md:px-4" disabled={busy !== null} aria-label="{REMOVE_LABEL} {name}"
              onclick={() => void save(row.key, row.key, names.filter((n) => n !== name), `${name} removed.`, REMOVE_LABEL)}>{REMOVE_LABEL}</Button>
          </li>
        {/each}
      </ul>
    {:else}
      <p class="line">{list.none}</p>
    {/if}
    <form class="add name-field" onsubmit={(e) => { e.preventDefault(); if (draft) void save(row.key, row.key, [...names, draft], `${draft} added.`, 'Add', undefined, () => { drafts[row.key] = ''; }); }}>
      <label class="field-label" for="team-{list.id}-name">{list.add}</label>
      <div class="add-line">
        <input id="team-{list.id}-name" type="text" bind:value={drafts[row.key]} autocomplete="off" autocapitalize="off" spellcheck="false"
          aria-describedby="team-{list.id}-hint" disabled={busy !== null} />
        <Button type="submit" size="sm" class="max-md:min-h-11 max-md:px-4" disabled={busy !== null || !draft}>Add</Button>
      </div>
      <p class="line" id="team-{list.id}-hint">{list.hint}</p>
    </form>
    <p class="line">{row.applies}</p>
    {@render changed(row)}
  </section>
{/snippet}

{#snippet changed(row: TeamRow)}
  <p class="line last">
    <span>{changedText(row as EntryRow)}</span>
    {#if row.last_change}
      <button type="button" class="link" id="team-b.{row.key}" disabled={busy !== null} aria-label="{UNDO_LABEL} the last change of {row.label}"
        onclick={() => undo(row)}>{UNDO_LABEL}</button>
    {/if}
  </p>
  {@render ask(row.key)}
  {@render said(row.key)}
{/snippet}

<header class="view-head">
  <p class="subtitle">{TEAM_SUBTITLE}</p>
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
  {#if mode}
    <section class="card" aria-labelledby="team-title">
      <h2 id="team-title">{TEAM_TITLE}</h2>
      <div class="switch">
        <span class="label">{mode.label}</span>
        <fieldset class="choice" disabled={busy !== null}>
          <legend class="sr-only">{mode.label}</legend>
          {#each mode.values as word (word)}
            <label class="opt opt-{word}" class:on={mode.value === word}>
              <input type="radio" id="team-mode-{word}" name="team-mode" value={word} checked={mode.value === word} disabled={busy !== null}
                aria-describedby="team-mode-d" onchange={() => void save(MODE, MODE, word, modeText(word), SWITCH_WORDS[word])} />
              <span>{SWITCH_WORDS[word] ?? word}</span>
            </label>
          {/each}
        </fieldset>
      </div>
      <p class="description" id="team-mode-d">{mode.description}</p>
      <p class="line">{mode.applies}</p>
      {#if answer.hardening === false}<p class="warn">{HARDENING_OFF_TEXT}</p>{/if}
      {@render changed(mode)}
    </section>
  {/if}

  {#if coordinator}
    <section class="card" aria-labelledby="team-coordinator">
      <h2 id="team-coordinator">{COORDINATOR_TITLE}</h2>
      <div class="switch">
        <span class="label">{coordinator.label}</span>
        <fieldset class="choice" disabled={busy !== null}>
          <legend class="sr-only">{coordinator.label}</legend>
          {#each coordinator.values as word (word)}
            <label class="opt opt-{word}" class:on={coordinator.value === word}>
              <input type="radio" id="team-coordinator-{word}" name="team-coordinator" value={word} checked={coordinator.value === word} disabled={busy !== null}
                aria-describedby="team-coordinator-d" onchange={() => void save(COORDINATOR, COORDINATOR, word, coordinatorText(word), 'Turn on')} />
              <span>{SWITCH_WORDS[word] ?? word}</span>
            </label>
          {/each}
        </fieldset>
      </div>
      <p class="description" id="team-coordinator-d">{coordinator.description}</p>
      <p class="line">{coordinator.applies}</p>
      {#if coordinator.value === 'on' && mode?.value !== 'on'}<p class="warn">{ROLES_NEEDED_TEXT}</p>{/if}
      {@render changed(coordinator)}
      {#if answer?.tool_use?.length}
        <div class="part">
          <h3 class="label">{TOOL_USE_TITLE}</h3>
          <dl class="uses">
            {#each answer.tool_use as row, i (i)}<div><dt>{row.label}</dt><dd>{row.use}</dd></div>{/each}
          </dl>
          <p class="line">{TEAM_TOOLS_NOTE}</p>
        </div>
      {/if}
      {#if check}
        <div class="part">
          <fieldset class="stack" disabled={busy !== null} aria-describedby="team-check-d">
            <legend class="label">{check.label}</legend>
            {#each check.values as word (word)}
              <label class="pick">
                <input type="radio" id="team-check-{word}" name="team-check" value={word} checked={check.value === word} disabled={busy !== null}
                  onchange={() => void save(CHECK, CHECK, word, `${CHECK_WORDS[word] ?? word}.`, CHECK_WORDS[word] ?? word)} />
                <span>{CHECK_WORDS[word] ?? word}</span>
              </label>
            {/each}
          </fieldset>
          <p class="description" id="team-check-d">{check.description} {CHECK_TRY_TEXT}</p>
          <p class="line">{check.applies}</p>
          {#if checked}<p class="line">{checked}</p>{/if}
          <p class="line">{CHECK_KEPT_TEXT}</p>
          {@render changed(check)}
        </div>
      {/if}
      {#if checkModel}
        <div class="part">
          <div class="add">
            <label class="label" for="team-check-model">{checkModel.label}</label>
            <select id="team-check-model" value={String(checkModel.value)} disabled={busy !== null} aria-describedby="team-check-model-d"
              onchange={(e) => void save(CHECK_MODEL, CHECK_MODEL, e.currentTarget.value, SAVED_TEXT)}>
              {#each checkModels as id (id)}<option value={id}>{id}</option>{/each}
            </select>
          </div>
          <p class="description" id="team-check-model-d">{checkModel.description}</p>
          {@render changed(checkModel)}
        </div>
      {/if}
    </section>
  {/if}

  {#if formation}
    <section class="card" aria-labelledby="team-formation">
      <h2 id="team-formation">{formation.label}</h2>
      <fieldset class="choice" disabled={busy !== null}>
        <legend class="sr-only">{formation.label}</legend>
        {#each formation.values as word (word)}
          <label class="opt opt-{word}" class:on={formation.value === word}>
            <input type="radio" id="team-formation-{word}" name="team-formation" value={word} checked={formation.value === word}
              aria-describedby="team-formation-d" onchange={() => void save(FORMATION, FORMATION, word, SAVED_TEXT, 'Turn on')} />
            <span>{SWITCH_WORDS[word] ?? word}</span>
          </label>
        {/each}
      </fieldset>
      <p class="description" id="team-formation-d">{formation.description}</p>
      <p class="line">{formation.applies}</p>
      {#if formation.value === 'on' && (coordinator?.value !== 'on' || mode?.value !== 'on' || !answer?.hardening)}
        <p class="warn">Automatic formation requires the coordinator, roles and tool lists, and task hardening.</p>
      {/if}
      {@render changed(formation)}
    </section>
  {/if}
  {#if resources}
    <section class="card" aria-labelledby="team-resources">
      <h2 id="team-resources">{resources.label}</h2>
      <fieldset class="choice" disabled={busy !== null}>
        <legend class="sr-only">{resources.label}</legend>
        {#each resources.values as word (word)}
          <label class="opt opt-{word}" class:on={resources.value === word}>
            <input type="radio" id="team-resources-{word}" name="team-resources" value={word} checked={resources.value === word}
              aria-describedby="team-resources-d" onchange={() => void save(RESOURCES, RESOURCES, word, SAVED_TEXT, 'Turn on')} />
            <span>{SWITCH_WORDS[word] ?? word}</span>
          </label>
        {/each}
      </fieldset>
      <p class="description" id="team-resources-d">{resources.description}</p>
      <p class="line">{resources.applies}</p>
      {@render changed(resources)}
    </section>
  {/if}
  {#if autoFinish}{@render onOff(autoFinish, 'auto-finish')}{/if}
  {#if review}
    <section class="card" aria-labelledby="team-review">
      <div class="switch">
        <h2 id="team-review">{review.label}</h2>
        <fieldset class="choice" disabled={busy !== null}>
          <legend class="sr-only">{review.label}</legend>
          {#each [false, true] as on (on)}
            <label class="opt opt-{on ? 'on' : 'off'}" class:on={review.value === on}>
              <input type="radio" id="team-review-{on}" name="team-review" checked={review.value === on}
                aria-describedby="team-review-d" onchange={() => void save(REVIEW, REVIEW, on, SAVED_TEXT, 'Turn off')} />
              <span>{reviewOnWords(on)}</span>
            </label>
          {/each}
        </fieldset>
      </div>
      <p class="description" id="team-review-d">{review.description}</p>
      <p class="line">{review.applies}</p>
      {@render changed(review)}
      {#if reviewModel}
        <div class="part">
          <div class="add">
            <label class="label" for="team-review-model">{reviewModel.label}</label>
            <select id="team-review-model" value={String(reviewModel.value)} disabled={busy !== null} aria-describedby="team-review-model-d"
              onchange={(e) => void save(REVIEW_MODEL, REVIEW_MODEL, e.currentTarget.value, SAVED_TEXT)}>
              {#each reviewModels as id (id)}<option value={id}>{reviewModelWords(id)}</option>{/each}
            </select>
          </div>
          <p class="description" id="team-review-model-d">{reviewModel.description}</p>
          <p class="line">{reviewModel.applies}</p>
          {@render changed(reviewModel)}
        </div>
      {/if}
      <div class="part">
        <h3 class="label">{ACTIVATE_TITLE}</h3>
        <p class="line" id="team-review-status">{reviewStatusText($store.data?.status ?? null)}</p>
        {#if $store.data?.status?.mode === 'blocked' && $store.data.status.problem}
          <p class="line" id="team-review-problem">{BLOCKED_WHY_LABEL} {$store.data.status.problem}</p>
        {/if}
        {#if mayActivate($store.data?.status ?? null) && asked?.where !== ACTIVATE}
          <p class="line">{ACTIVATE_TEXT}</p>
          <p class="line">{activateSentence(review.value, reviewModel?.value)}</p>
          <div class="actions">
            <Button variant="outline" size="sm" id="team-s.{ACTIVATE}" class="max-md:min-h-11 max-md:px-4" disabled={busy !== null}
              onclick={askActivate}>{ACTIVATE_LABEL}</Button>
          </div>
        {/if}
        {@render ask(ACTIVATE)}
        {@render said(ACTIVATE)}
      </div>
    </section>
  {/if}
  {#if sharedOut}{@render onOff(sharedOut, 'shared-out')}{/if}
  {#each NAME_LISTS as list (list.key)}
    {@const row = entries.find((e) => e.key === list.key)}
    {#if row}{@render nameList(row, list)}{/if}
  {/each}
  {#if makeRepositories}
    <section class="card" aria-labelledby="team-make-repositories">
      <h2 id="team-make-repositories">{makeRepositories.label}</h2>
      <fieldset class="choice" disabled={busy !== null}>
        <legend class="sr-only">{makeRepositories.label}</legend>
        {#each makeRepositories.values as word (word)}
          <label class="opt opt-{word}" class:on={makeRepositories.value === word}>
            <input type="radio" id="team-make-repositories-{word}" name="team-make-repositories" value={word} checked={makeRepositories.value === word}
              aria-describedby="team-make-repositories-d" onchange={() => void save(MAKE_REPOSITORIES, MAKE_REPOSITORIES, word, SAVED_TEXT, 'Turn on')} />
            <span>{SWITCH_WORDS[word] ?? word}</span>
          </label>
        {/each}
      </fieldset>
      <p class="description" id="team-make-repositories-d">{makeRepositories.description}</p>
      <p class="line">{makeRepositories.applies}</p>
      {@render changed(makeRepositories)}
    </section>
  {/if}
  {#if coordinator}<LimitsTab team read={$store.lastUpdated} />{/if}

  {#if modelsRow}
    <section class="card" aria-labelledby="team-models">
      <h2 id="team-models">{MODELS_TITLE}</h2>
      <p class="description">{modelsRow.description}</p>
      <ul class="rows" aria-labelledby="team-models">
        {#each inUse as id (id)}
          {@const model = models.find((m) => m.id === id)}
          <li class="row">
            <div class="what">
              <span class="value">{id}</span>
              {#if model?.configured}<span class="tag">{SERVER_MODEL_TEXT}</span>{/if}
              {#if model?.note}<p class="line">{model.note}</p>{/if}
            </div>
            {#if inUse.length > 1}
              <Button variant="outline" size="sm" class="max-md:min-h-11 max-md:px-4" disabled={busy !== null} aria-label="{REMOVE_LABEL} {id}"
                onclick={() => void save(MODELS, MODELS, inUse.filter((m) => m !== id), `${id} removed.`)}>{REMOVE_LABEL}</Button>
            {/if}
          </li>
        {/each}
      </ul>
      {#if offered.length}
        <form class="add" onsubmit={(e) => { e.preventDefault(); void addModel(); }}>
          <label class="field-label" for="team-model">{ADD_MODEL_LABEL}</label>
          <div class="add-line">
            <select id="team-model" value={picked.id} disabled={busy !== null}
              onchange={(e) => { picked = { id: e.currentTarget.value, at: newest(modelsRow) }; }}>
              <option value="">{PICK_TEXT}</option>
              {#each offered as model (model.id)}<option value={model.id}>{model.id}</option>{/each}
            </select>
            <Button type="submit" size="sm" class="max-md:min-h-11 max-md:px-4" disabled={busy !== null || !offered.some((m) => m.id === picked.id) || modelsMoved}>Add</Button>
          </div>
          {#if offered.find((m) => m.id === picked.id)?.note}<p class="line">{offered.find((m) => m.id === picked.id)?.note}</p>{/if}
          {#if told.models}{@render moved(modelsMovedText(inUse), KEEP_LABEL, () => void keepModel())}{/if}
        </form>
      {/if}
      {#if modelsRow.source === 'default'}<p class="line">{DEFAULT_MODELS_TEXT}</p>{/if}
      <div class="foot">
        {#if modelsRow.source === 'owner'}
          <button type="button" class="link" disabled={busy !== null}
            onclick={() => void change(MODELS, () => resetTeam(MODELS), SAVED_TEXT, DEFAULT_MODELS_LABEL)}>{DEFAULT_MODELS_LABEL}</button>
        {/if}
        {@render changed(modelsRow)}
      </div>
      {#if fileModel}
        <div class="part">
          <div class="add">
            <label class="label" for="team-file-model">{fileModel.label}</label>
            <select id="team-file-model" value={String(fileModel.value)} disabled={busy !== null} aria-describedby="team-file-model-d"
              onchange={(e) => void save(FILE_MODEL, FILE_MODEL, e.currentTarget.value, SAVED_TEXT)}>
              {#each fileModels as id (id)}<option value={id}>{id}</option>{/each}
            </select>
          </div>
          <p class="description" id="team-file-model-d">{fileModel.description}</p>
          {@render changed(fileModel)}
        </div>
      {/if}
    </section>
  {/if}

  {#snippet picker(chosen: string[], flip: (name: string) => void, first: string, pool: ToolChoice[])}
    <div class="sides">
      {#each TOOL_SIDES as side, s (side.key)}
        <fieldset class="side side-{side.key}" disabled={busy !== null}>
          <legend>{side.words}</legend>
          {#each pool.filter(side.has) as tool, t (tool.name)}
            <label class="pick">
              <input id={s === 0 && t === 0 ? first : undefined} type="checkbox" checked={chosen.includes(tool.name)} onchange={() => flip(tool.name)} />
              <span>{tool.label}</span>
            </label>
          {/each}
        </fieldset>
      {/each}
    </div>
  {/snippet}

  {#snippet editor(name: string | null)}
    {#if editing}
      <form class="editor" aria-label={name === null ? NEW_SET_LABEL : `Edit the set ${name}`} onsubmit={(e) => { e.preventDefault(); void saveSet(); }}>
        {#if name === null}
          <div class="name-field">
            <label class="field-label" for="team-set-name">{SET_NAME_LABEL}</label>
            <input id="team-set-name" type="text" bind:value={newName} autocomplete="off" autocapitalize="off" spellcheck="false"
              aria-describedby="team-set-hint" aria-invalid={nameProblem !== null} disabled={busy !== null} />
            <p id="team-set-hint" class="line" class:bad={nameProblem !== null}>{nameProblem ?? SET_NAME_HINT}</p>
          </div>
        {/if}
        {@render picker(editing.tools, toggle, 'team-set-first', tools)}
        {#if clash}<p class="clash" role="alert">{clash}</p>{/if}
        {#if told.sets}{@render moved(setMovedText(name, editing.base, sets, tools), KEEP_LABEL, () => void keepSet())}{/if}
        <div class="actions">
          <Button id="team-set-save" type="submit" size="sm" class="max-md:min-h-11 max-md:px-4"
            disabled={busy !== null || setsMoved || clash !== null || editing.tools.length === 0 || (name === null && (!newName || nameProblem !== null))}>{busy === SETS ? 'Saving…' : 'Save set'}</Button>
          <Button type="button" variant="outline" size="sm" class="max-md:min-h-11 max-md:px-4" disabled={busy !== null} onclick={() => void closeEdit()}>{CANCEL_LABEL}</Button>
          {#if name !== null && Object.hasOwn(sets, name) && Object.keys(sets).length > 1}
            <button type="button" class="link danger" disabled={busy !== null || setsMoved} onclick={() => void removeSet(name)}>Remove this set</button>
          {/if}
        </div>
      </form>
    {/if}
  {/snippet}

  {#if setsRow}
    <section class="card" aria-labelledby="team-sets">
      <h2 id="team-sets">{SETS_TITLE}</h2>
      <p class="description">{setsRow.description}</p>
      <ul class="rows" aria-labelledby="team-sets">
        {#each setNames as name (name)}
          <li class="row set">
            {#if editing?.name === name}
              <span class="value strong">{name}</span>
              {@render editor(name)}
            {:else}
              <div class="what">
                <span class="value strong">{name}</span>
                <p class="words">{sets[name].map((tool) => toolWords(tool, tools)).join(', ')}</p>
                {#if Object.hasOwn(skipped, name)}<p class="clash">{skipped[name]} A task that names this set is refused until you change it.</p>{/if}
              </div>
              <Button id="team-set.{name}" variant="outline" size="sm" class="max-md:min-h-11 max-md:px-4" disabled={busy !== null || editing !== null}
                aria-label="Edit the set {name}" onclick={() => void edit(name)}>Edit</Button>
            {/if}
          </li>
        {/each}
      </ul>
      {#if editing !== null && editing.name === null}
        {@render editor(null)}
      {:else}
        <div class="foot-actions">
          <Button id="team-new-set" variant="outline" size="sm" class="max-md:min-h-11 max-md:px-4" disabled={busy !== null || editing !== null}
            onclick={() => void edit(null)}>{NEW_SET_LABEL}</Button>
          {#if setsRow.source === 'owner'}
            <button type="button" class="link" disabled={busy !== null || editing !== null}
              onclick={() => void change(SETS, () => resetTeam(SETS), SAVED_TEXT, DEFAULT_SETS_LABEL)}>{DEFAULT_SETS_LABEL}</button>
          {/if}
        </div>
      {/if}
      <div class="foot">{@render changed(setsRow)}</div>
    </section>
  {/if}

  {#if rolesRow}
    <section class="card" aria-labelledby="team-roles">
      <h2 id="team-roles">{ROLES_TITLE}</h2>
      <p class="description">{rolesRow.description}</p>
      {#if skills.length > SEARCH_AT}
        <div class="name-field">
          <label class="field-label" for="team-search">Search skills</label>
          <input id="team-search" type="search" bind:value={search} autocomplete="off" spellcheck="false" />
        </div>
      {/if}
      {#if skills.length === 0}
        <p class="line">{NO_ROLES_TEXT}</p>
      {:else if shown.length === 0}
        <p class="line" role="status">No skill matches.</p>
      {/if}
      <ul class="rows" aria-labelledby="team-roles">
        {#each shown as role (role.id)}
          {@const state = roleState(role)}
          {@const text = texts[role.id]}
          <li class="row role">
            <div class="what">
              <span class="value strong">{role.name}</span>
              <p class="state state-{state}">{roleText(role)}</p>
              {#if role.description}<p class="words clamp">{role.description}</p>{/if}
            </div>
            <div class="buttons">
              {#if state !== 'broken'}
                <Button id="team-b.{role.id}" variant={state === 'changed' ? 'default' : 'outline'} size="sm" class="max-md:min-h-11 max-md:px-4" disabled={busy !== null}
                  aria-expanded={open === role.id} aria-label="{state === 'none' ? 'Use as a role' : state === 'changed' ? 'See what changed in' : 'Read'} {role.name}"
                  onclick={() => void show(role)}>{open === role.id ? 'Close' : state === 'none' ? 'Use as a role' : state === 'changed' ? 'See what changed' : 'Read'}</Button>
              {/if}
              {#if state !== 'none'}
                <Button id="team-s.{role.id}" variant="outline" size="sm" class="max-md:min-h-11 max-md:px-4" disabled={busy !== null} aria-label="Stop using {role.name} as a role"
                  onclick={() => void stop(role)}>Stop using</Button>
              {/if}
            </div>
            <div class="under">
              {#if open === role.id && text}
                {@const read = versionState(text)}
                <div class="paper" id="team-text.{role.id}" tabindex="-1" role="region" aria-label="The text of {role.name}">
                  {#if read === 'changed'}
                    <p class="line">Version {text.approved_version} to version {text.version}. Lines taken out are red, lines added are green.</p>
                    <div class="body">{#each diffLines(text.approved_text ?? '', text.text ?? '') as part, i (i)}{#if part.kind === 'removed'}<del>{part.text || ' '}</del>{:else if part.kind === 'added'}<ins>{part.text || ' '}</ins>{:else}<span>{part.text || ' '}</span>{/if}{/each}</div>
                  {:else}
                    <p class="line">Version {text.version}. A task given this role gets this text as its instructions.</p>
                    <div class="body">{(read === 'role' ? text.approved_text : text.text) || NO_TEXT}</div>
                  {/if}
                  {#if told.roles}{@render moved(ROLES_MOVED_TEXT, READ_AGAIN_LABEL, () => void readText(role.id))}{/if}
                  {#if read !== 'role'}
                    <div class="actions">
                      <Button size="sm" class="max-md:min-h-11 max-md:px-4" disabled={busy !== null || rolesMoved || !text.text}
                        onclick={() => void approve(text)}>{busy === role.id ? 'Saving…' : `Approve version ${text.version}`}</Button>
                    </div>
                  {/if}
                </div>
              {/if}
              {@render ask(role.id)}
              {@render said(role.id)}
            </div>
          </li>
        {/each}
      </ul>
      <div class="foot">{@render changed(rolesRow)}</div>
    </section>
  {/if}

  {#snippet typeEditor(name: string | null)}
    {#if typing}
      <form class="editor" aria-label={name === null ? NEW_TYPE_LABEL : `Edit the type ${name}`} onsubmit={(e) => { e.preventDefault(); void saveType(); }}>
        <!-- A built-in type keeps its name: a coordinator asks for it by that name. -->
        {#if name === null || !Object.hasOwn(builtin, name)}
          <div class="name-field">
            <label class="field-label" for="team-type-name">Name of the type</label>
            <input id="team-type-name" type="text" bind:value={typeName} autocomplete="off" autocapitalize="off" spellcheck="false"
              aria-describedby="team-type-hint" aria-invalid={typeProblem !== null} disabled={busy !== null} />
            <p id="team-type-hint" class="line" class:bad={typeProblem !== null}>{typeProblem ?? TYPE_NAME_HINT}</p>
          </div>
        {/if}
        <div class="name-field wide">
          <label class="field-label" for="team-type-about">{ABOUT_LABEL}</label>
          <textarea id="team-type-about" rows="2" bind:value={typing.draft.about} maxlength="200" autocomplete="off" disabled={busy !== null}></textarea>
        </div>
        <div class="choose">
          {#if Object.keys(sets).length}
            <div class="add">
              <label class="field-label" for="team-type-set">{FROM_SET_LABEL}</label>
              <select id="team-type-set" value="" disabled={busy !== null}
                onchange={(e) => { const set = sets[e.currentTarget.value]; if (set && typing) typing = { ...typing, draft: { ...typing.draft, tools: set.filter((tool) => memberTools.some((t) => t.name === tool)) } }; e.currentTarget.value = ''; }}>
                <option value="">{PICK_TEXT}</option>
                {#each Object.keys(sets).sort() as set (set)}<option value={set}>{set}</option>{/each}
              </select>
            </div>
          {/if}
          <div class="add">
            <label class="field-label" for="team-type-role">Role</label>
            <select id="team-type-role" bind:value={typing.draft.role} disabled={busy !== null}>
              <option value="">{NO_ROLE_TEXT}</option>
              {#each roleChoices as choice (choice)}<option value={choice}>{choice}</option>{/each}
              {#if typing.draft.role && !roleChoices.includes(typing.draft.role)}<option value={typing.draft.role}>{typing.draft.role}</option>{/if}
            </select>
          </div>
          <div class="add">
            <label class="field-label" for="team-type-model">Model</label>
            <select id="team-type-model" bind:value={typing.draft.model} disabled={busy !== null}>
              <option value="">{ANY_MODEL_TEXT}</option>
              {#each typeModels as id (id)}<option value={id}>{id}</option>{/each}
              {#if typing.draft.model && !typeModels.includes(typing.draft.model)}<option value={typing.draft.model}>{typing.draft.model}</option>{/if}
            </select>
          </div>
        </div>
        <p class="field-label tools-label">Tools</p>
        {@render picker(typing.draft.tools, toggleType, 'team-type-first', memberTools)}
        {#if typeClash}<p class="clash" role="alert">{typeClash}</p>{/if}
        {#if needsSandbox(typing.draft.tools, tools)}<p class="state">{SANDBOX_NEEDED_TEXT}</p>{/if}
        {#if typesMoved && busy === null}{@render moved('The member types were changed after you began this edit. They are shown as they are now, and your draft is still here: saving it replaces them.', KEEP_LABEL, keepType)}{/if}
        <div class="actions">
          <Button type="submit" size="sm" class="max-md:min-h-11 max-md:px-4"
            disabled={busy !== null || typesMoved || typeClash !== null || typing.draft.tools.length === 0 || !typing.draft.about.trim() || !typeName || typeProblem !== null}>{busy === TYPES ? 'Saving…' : 'Save type'}</Button>
          <Button type="button" variant="outline" size="sm" class="max-md:min-h-11 max-md:px-4" disabled={busy !== null} onclick={() => void closeType()}>{CANCEL_LABEL}</Button>
          {#if name !== null && Object.hasOwn(types, name)}
            <button type="button" class="link danger" disabled={busy !== null || typesMoved} onclick={() => void removeType(name)}>{Object.hasOwn(builtin, name) ? 'Hide this type' : 'Remove this type'}</button>
          {/if}
        </div>
      </form>
    {/if}
  {/snippet}

  {#if typesRow}
    <section class="card" aria-labelledby="team-types">
      <h2 id="team-types">{TYPES_TITLE}</h2>
      <p class="description">{typesRow.description}</p>
      <ul class="rows" aria-labelledby="team-types">
        {#each typeNames as name (name)}
          {@const type = types[name]}
          {@const built = Object.hasOwn(builtin, name)}
          <li class="row set">
            {#if typing?.name === name}
              <span class="value strong">{name}</span>
              {@render typeEditor(name)}
            {:else if !type}
              <div class="what">
                <span class="value strong muted">{name}</span>
                <p class="line">{HIDDEN_TEXT}</p>
              </div>
              <Button id="team-type.{name}" variant="outline" size="sm" class="max-md:min-h-11 max-md:px-4" disabled={busy !== null || typing !== null}
                aria-label="{SHOW_LABEL}: {name}" onclick={() => void builtAgain(name, `The type ${name} is shown again.`)}>{SHOW_LABEL}</Button>
            {:else}
              <div class="what">
                <span class="value strong">{name}</span>
                {#if built}<span class="tag" class:tag-edited={Object.hasOwn(saved, name)}>{Object.hasOwn(saved, name) ? EDITED_TEXT : BUILT_IN_TEXT}</span>{/if}
                <p class="words">{type.about}</p>
                <p class="line">{[`Tools: ${type.tools.map((tool) => toolWords(tool, tools)).join(', ')}.`, type.role && `Role ${type.role}.`, type.model && `Model ${type.model}.`].filter(Boolean).join(' ')}</p>
                {#if needsSandbox(type.tools, tools)}<p class="state">{SANDBOX_NEEDED_TEXT}</p>{/if}
                {#if Object.hasOwn(skippedTypes, name)}<p class="clash">{skippedTypes[name]} A task given this type is refused until you change it.</p>{/if}
                {#if built && Object.hasOwn(saved, name)}
                  <button type="button" class="link back" disabled={busy !== null || typing !== null} aria-label="{BACK_LABEL}: {name}"
                    onclick={() => void builtAgain(name, `The type ${name} is as built in again.`)}>{BACK_LABEL}</button>
                {/if}
              </div>
              <Button id="team-type.{name}" variant="outline" size="sm" class="max-md:min-h-11 max-md:px-4" disabled={busy !== null || typing !== null}
                aria-label="Edit the type {name}" onclick={() => void editType(name)}>Edit</Button>
            {/if}
          </li>
        {/each}
      </ul>
      {#if typeNames.length === 0 && typing === null}<p class="line">No types yet. A type names what a member does, its tools, and its role and model.</p>{/if}
      {#if typing !== null && typing.name === null}
        {@render typeEditor(null)}
      {:else}
        <div class="foot-actions">
          <Button id="team-new-type" variant="outline" size="sm" class="max-md:min-h-11 max-md:px-4" disabled={busy !== null || typing !== null}
            onclick={() => void editType(null)}>{NEW_TYPE_LABEL}</Button>
          {#if typesRow.source === 'owner'}
            <button type="button" class="link" disabled={busy !== null || typing !== null}
              onclick={() => void change(TYPES, () => resetTeam(TYPES), SAVED_TEXT, 'Use the built-in types only')}>Use the built-in types only</button>
          {/if}
        </div>
      {/if}
      <div class="foot">{@render changed(typesRow)}</div>
    </section>
  {/if}

  <section class="card" aria-labelledby="team-log">
    <h2 id="team-log">{LOG_TITLE}</h2>
    {#if changes.length === 0}
      <p class="line">{NO_CHANGES_TEXT}</p>
    {:else}
      <ul class="log">
        {#each changes as item (item.id)}<li>{teamChangeLine(item, skills, builtin)}</li>{/each}
      </ul>
    {/if}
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
  .description { font-size: 0.8125rem; margin: 0; max-width: 72ch; }
  .line { font-size: 0.75rem; color: var(--muted); margin: 0.25rem 0 0; overflow-wrap: anywhere; max-width: 72ch; }
  .last { display: flex; flex-wrap: wrap; align-items: baseline; gap: 0 0.625rem; }
  .warn { font-size: 0.8125rem; color: var(--warn-text); margin: 0.375rem 0 0; max-width: 72ch; }
  .label { font-size: 0.875rem; font-weight: 600; overflow-wrap: anywhere; }
  .switch { display: grid; grid-template-columns: minmax(0, 1fr) auto; align-items: center; gap: 0.25rem 1rem; padding: 0.25rem 0; }
  /* The two words as one pill, as the Tools tab has them. */
  .choice { display: inline-flex; border: 0; margin: 0; padding: 2px; border-radius: var(--ctl-radius); background: var(--wash); min-width: 0; }
  .choice:disabled { opacity: 0.7; }
  .opt { position: relative; display: inline-flex; align-items: center; padding: 0.25rem 0.75rem; border-radius: var(--ctl-radius);
    font-size: 0.8125rem; color: var(--muted); cursor: pointer; white-space: nowrap;
    transition: background var(--transition), color var(--transition); }
  .choice:disabled .opt { cursor: default; }
  .opt input { position: absolute; opacity: 0; width: 1px; height: 1px; margin: 0; }
  .opt:has(input:focus-visible) { outline: 2px solid var(--focus-ring); outline-offset: 2px; }
  .opt-on.on { background: var(--ok-bg); color: var(--ok-text); font-weight: 600; }
  .opt-off.on { background: var(--surface); color: var(--text); font-weight: 600; box-shadow: var(--card-shadow); }
  /* A second setting of one card, and its answers one under the other: they are whole sentences. */
  .part { margin-top: 1rem; padding-top: 0.875rem; border-top: 1px solid var(--border); }
  .stack { border: 0; margin: 0 0 0.375rem; padding: 0; min-width: 0; }
  .stack legend { padding: 0; margin-bottom: 0.25rem; }
  .stack:disabled .pick { cursor: default; }
  .part .add { margin: 0 0 0.25rem; }
  .part h3 { margin: 0; }
  .uses { margin: 0.375rem 0 0; font-size: 0.8125rem; max-width: 36rem; }
  .uses div { display: flex; justify-content: space-between; gap: 0.25rem 1rem; padding: 0.25rem 0; border-top: 1px solid var(--border); }
  .uses div:first-child { border-top: 0; }
  .uses dt { min-width: 0; overflow-wrap: anywhere; }
  .uses dd { margin: 0; color: var(--muted); white-space: nowrap; }
  .rows { list-style: none; margin: 0.5rem 0 0; padding: 0; }
  /* A model, a set or a skill: what it is at the left, what can be done at the right, what is open under both. */
  .row { display: grid; grid-template-columns: minmax(0, 1fr) auto; align-items: start; gap: 0.25rem 1rem; padding: 0.625rem 0;
    border-top: 1px solid var(--border); min-width: 0; }
  .row:first-child { border-top: 0; }
  .what { min-width: 0; }
  .value { font-size: 0.875rem; overflow-wrap: anywhere; }
  .strong { font-weight: 600; }
  .words { font-size: 0.8125rem; margin: 0.125rem 0 0; max-width: 72ch; overflow-wrap: anywhere; }
  .clamp { color: var(--muted); display: -webkit-box; -webkit-line-clamp: 2; line-clamp: 2; -webkit-box-orient: vertical; overflow: hidden; }
  .tag { display: inline-block; margin-left: 0.5rem; padding: 0 0.5rem; border-radius: var(--ctl-radius); background: var(--wash);
    font-size: 0.75rem; color: var(--muted); }
  .state { font-size: 0.75rem; margin: 0.125rem 0 0; color: var(--muted); }
  .state-role { color: var(--ok-text); font-weight: 600; }
  .state-changed, .state-broken { color: var(--warn-text); font-weight: 600; }
  .buttons { display: flex; flex-wrap: wrap; gap: 0.5rem; justify-content: flex-end; }
  .under { grid-column: 1 / -1; min-width: 0; }
  .actions, .foot-actions { display: flex; gap: 0.5rem 0.75rem; flex-wrap: wrap; align-items: center; margin-top: 0.625rem; }
  .foot { margin-top: 0.5rem; }
  .link { border: 0; background: none; padding: 0; font: inherit; font-size: 0.75rem; color: var(--accent-text); text-decoration: underline;
    text-underline-offset: 2px; cursor: pointer; }
  .link:disabled { color: var(--muted); cursor: default; }
  .link:focus-visible { outline: 2px solid var(--focus-ring); outline-offset: 2px; border-radius: var(--radius-sm); }
  .danger { color: var(--err-text); }
  .add, .name-field { display: flex; flex-direction: column; gap: 0.25rem; margin: 0.5rem 0 0; max-width: 28rem; }
  .field-label { font-size: 0.75rem; font-weight: 600; color: var(--muted); }
  .add-line { display: flex; align-items: center; gap: 0.5rem; }
  .add-line select, .add-line input { flex: 1 1 auto; min-width: 0; }
  select, .name-field input { height: 2rem; padding: 0 0.625rem; background: var(--surface); border: 1px solid var(--field-border);
    border-radius: var(--radius-sm); color: var(--text); font: inherit; font-size: 0.875rem; max-width: 100%; }
  select:focus-visible, .name-field input:focus-visible { outline: 2px solid var(--focus-ring); outline-offset: 2px; }
  select:disabled, .name-field input:disabled { opacity: 0.6; }
  .bad { color: var(--err-text); }
  .editor { grid-column: 1 / -1; margin-top: 0.375rem; padding: 0.75rem 0.875rem; border-radius: var(--card-radius-sm); background: var(--wash); min-width: 0; }
  .editor .name-field { margin: 0 0 0.75rem; }
  .editor .wide { max-width: 44rem; }
  .name-field textarea { padding: 0.375rem 0.625rem; background: var(--surface); border: 1px solid var(--field-border); border-radius: var(--radius-sm);
    color: var(--text); font: inherit; font-size: 0.875rem; line-height: 1.4; resize: vertical; max-width: 100%; }
  .name-field textarea:focus-visible { outline: 2px solid var(--focus-ring); outline-offset: 2px; }
  .name-field textarea:disabled { opacity: 0.6; }
  /* Where a type's tools start, its role and its model: side by side while they fit. */
  .choose { display: flex; flex-wrap: wrap; gap: 0.5rem 1rem; margin: 0 0 0.75rem; }
  .choose .add { margin: 0; flex: 1 1 12rem; max-width: 16rem; }
  .tools-label { margin: 0 0 0.25rem; }
  .muted { color: var(--muted); }
  .tag-edited { background: var(--warn-bg); color: var(--warn-text); }
  .back { margin-top: 0.25rem; }
  .sides { display: grid; grid-template-columns: repeat(3, minmax(0, 1fr)); gap: 0.75rem 1.25rem; }
  .side { border: 0; margin: 0; padding: 0; min-width: 0; }
  .side legend { padding: 0; margin-bottom: 0.25rem; font-size: 0.8125rem; font-weight: 600; }
  .side-private legend { color: var(--accent-text); }
  .side-out legend { color: var(--warn-text); }
  .pick { display: flex; align-items: center; gap: 0.5rem; padding: 0.1875rem 0; font-size: 0.8125rem; cursor: pointer; }
  .side:disabled .pick { cursor: default; }
  .pick input { width: 1rem; height: 1rem; margin: 0; flex: none; }
  .pick input:focus-visible { outline: 2px solid var(--focus-ring); outline-offset: 2px; }
  .clash { font-size: 0.8125rem; color: var(--err-text); margin: 0.5rem 0 0; max-width: 72ch; overflow-wrap: anywhere; }
  .ask { margin: 0.5rem 0; padding: 0.75rem 0.875rem; border-radius: var(--card-radius-sm); background: var(--warn-bg);
    border: 1px solid var(--warn-border); max-width: 72ch; }
  .sentence { margin: 0; font-size: 0.8125rem; overflow-wrap: anywhere; }
  .ask:focus, .paper:focus { outline: 2px solid var(--focus-ring); outline-offset: 2px; }
  /* A role's text as it will be given: the owner reads it before approving it. */
  .paper { margin-top: 0.5rem; padding: 0.75rem 0.875rem; border-radius: var(--card-radius-sm); background: var(--wash); min-width: 0; }
  .paper .line { margin: 0 0 0.5rem; }
  .body { max-height: 24rem; overflow: auto; font-size: 0.8125rem; line-height: 1.5; white-space: pre-wrap; overflow-wrap: anywhere; max-width: 80ch; }
  .body span, .body ins, .body del { display: block; padding: 0 0.375rem; }
  .body ins { background: var(--ok-bg); color: var(--ok-text); text-decoration: none; }
  .body del { background: var(--err-bg); color: var(--err-text); text-decoration: line-through; }
  .note { font-size: 0.8125rem; color: var(--save-ok); margin: 0.375rem 0 0; width: fit-content; max-width: 100%; overflow-wrap: anywhere; }
  .note-err { color: var(--save-err); }
  .note:focus { outline: 2px solid var(--focus-ring); outline-offset: 2px; border-radius: var(--radius-sm); }
  .log { list-style: none; margin: 0.25rem 0 0; padding: 0; font-size: 0.8125rem; }
  .log li { padding: 0.375rem 0; border-top: 1px solid var(--border); overflow-wrap: anywhere; }
  .log li:first-child { border-top: 0; }
  @media (max-width: 768px) {
    .opt { min-height: 2.75rem; padding: 0 1rem; }
    .sides { grid-template-columns: minmax(0, 1fr); }
    .pick { min-height: 2.75rem; }
    .role { grid-template-columns: minmax(0, 1fr); }
    .buttons { justify-content: flex-start; }
    .link { min-height: 2.75rem; font-size: 0.8125rem; }
    select, .name-field input { height: 2.75rem; }
    .add, .name-field { max-width: none; }
  }
</style>
