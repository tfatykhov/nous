<script lang="ts">
  import { Button } from '../../lib/ui/button';
  import {
    FILES_ACCEPT, FILES_HINT, FILES_KINDS_TEXT, FILES_NONE_TEXT, attachFiles, kindWord, refusalText, removeFile, sizeText,
    type GoalAttachment,
  } from '../../lib/goals';

  // The files you attached to a goal: each by its name, kind and size, with Remove; and Add files while the goal is
  // not finished. Each file goes up on its own (POST /goals/{ref}/attachments), so one the server refuses names itself
  // with the server's sentence and the others still go. Ids: `goal-u.<ref>` (the picker), `goal-u.<ref>.<id>` (Remove), `goal-u.<ref>.kinds`.
  let {
    ref,
    files,
    canAdd,
    onChanged,
  }: { ref: string; files: GoalAttachment[]; canAdd: boolean; onChanged: () => Promise<void> } = $props();

  let busy = $state(false);
  let note = $state<{ ok: boolean; lines: string[] } | null>(null);

  async function add(e: Event & { currentTarget: HTMLInputElement }) {
    const input = e.currentTarget;
    const chosen = [...(input.files ?? [])];
    input.value = ''; // the same file can be chosen again
    if (!chosen.length || busy) return;
    busy = true;
    note = null;
    try {
      const failed = await attachFiles(ref, chosen);
      const added = chosen.length - failed.length;
      if (added) await onChanged();
      note = failed.length
        ? { ok: false, lines: [`${added ? `${added} attached. ` : ''}Not attached:`, ...failed] }
        : { ok: true, lines: [added === 1 ? 'Attached.' : `${added} files attached.`] };
    } finally {
      busy = false;
    }
  }

  async function remove(file: GoalAttachment) {
    if (busy) return;
    busy = true;
    note = null;
    try {
      await removeFile(ref, file.id);
      await onChanged();
      note = { ok: true, lines: [`${file.name} was removed.`] };
    } catch (err) {
      note = { ok: false, lines: [`${file.name} was not removed. ${refusalText(err)}`] };
    } finally {
      busy = false;
    }
  }
</script>

{#if files.length}
  <ul class="files">
    {#each files as file (file.id)}
      <li>
        <span class="name">{file.name}</span>
        <span class="meta">{kindWord(file.media_type)}, {sizeText(file.bytes)}</span>
        <span class="act"><Button id="goal-u.{ref}.{file.id}" size="sm" variant="outline" class="max-md:min-h-11 max-md:px-4" disabled={busy}
          aria-label="Remove {file.name}" onclick={() => void remove(file)}>Remove</Button></span>
      </li>
    {/each}
  </ul>
{:else}
  <p class="none">{FILES_NONE_TEXT}</p>
{/if}
<p class="hint">{FILES_HINT}</p>
{#if canAdd}
  <div class="add">
    <label class="pick" class:busy>
      <input id="goal-u.{ref}" class="sr-only" type="file" multiple accept={FILES_ACCEPT} disabled={busy}
        aria-describedby="goal-u.{ref}.kinds" onchange={add} />
      {busy ? 'Attaching…' : 'Add files'}
    </label>
    <span class="hint" id="goal-u.{ref}.kinds">{FILES_KINDS_TEXT}</span>
  </div>
{/if}
{#if note}
  <div class={note.ok ? 'result' : 'result result-err'} role={note.ok ? 'status' : 'alert'}>
    {#each note.lines as line (line)}<p>{line}</p>{/each}
  </div>
{/if}

<style>
  .files { list-style: none; margin: 0; padding: 0; }
  .files li { display: grid; grid-template-columns: minmax(0, 1fr) auto auto; align-items: center; gap: 0.25rem 0.75rem;
    padding: 0.5rem 0; border-top: 1px solid var(--border); font-size: 0.8125rem; }
  .files li:first-child { border-top: 0; }
  .name { font-weight: 600; overflow-wrap: anywhere; min-width: 0; }
  .meta { color: var(--muted); white-space: nowrap; }
  .none { margin: 0; font-size: 0.8125rem; color: var(--muted); }
  .hint { font-size: 0.75rem; color: var(--muted); margin: 0.5rem 0 0; max-width: 72ch; }
  .add { display: flex; align-items: center; flex-wrap: wrap; gap: 0.375rem 0.75rem; margin-top: 0.75rem; }
  .add .hint { margin: 0; }
  .pick { display: inline-flex; align-items: center; height: 2rem; padding: 0 0.75rem; border: 1px solid var(--field-border);
    border-radius: var(--radius-sm); background: var(--surface); color: var(--text); font-size: 0.8125rem; font-weight: 500;
    cursor: pointer; transition: background var(--transition); }
  .pick:hover { background: var(--wash); }
  .pick:focus-within { outline: 2px solid var(--focus-ring); outline-offset: 2px; }
  .pick.busy { opacity: 0.6; cursor: progress; }
  .result { margin-top: 0.5rem; font-size: 0.8125rem; color: var(--save-ok); overflow-wrap: anywhere; }
  .result p { margin: 0; }
  .result-err { color: var(--warn-text); }
  @media (max-width: 768px) {
    .files li { grid-template-columns: minmax(0, 1fr) auto; }
    .files li .meta { grid-column: 1; grid-row: 2; }
    .act { grid-column: 2; grid-row: 1 / span 2; }
    .pick { height: 2.75rem; padding: 0 1rem; }
  }
</style>
