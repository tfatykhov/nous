<script lang="ts">
  import {
    FILES_GONE_TEXT, RESTARTED_TEXT, WAIT_PILL, givenText, modelText, notStartedText, taskWord, tokensText, waitsFor,
    type TeamMessage, type TeamTask,
  } from '../../lib/teams';
  import type { GoalAttachment } from '../../lib/goals';

  // The tasks of a session, one row each. A row opens what the member was asked, what it may use,
  // what it was given (a goal's file by its name) and the files it made.
  // The rows stack where the card itself is narrow, whatever the window is. `ended`: its session has.
  let { tasks, messages, ended, attachments = [] }: { tasks: TeamTask[]; messages: TeamMessage[]; ended: boolean; attachments?: GoalAttachment[] } = $props();

  let open = $state<number | null>(null);
  const about = (n: number) => messages.filter((m) => m.task === n).length;
</script>

<div class="tasks">
<table>
  <thead>
    <tr>
      <th scope="col">Task</th><th scope="col">Member</th><th scope="col">Model</th><th scope="col">State</th>
      <th scope="col" class="num">Tokens</th><th scope="col">Waits for</th>
    </tr>
  </thead>
  <tbody>
    {#each tasks as task (task.n)}
      {@const word = taskWord(task.state)}
      {@const waits = waitsFor(task, ended)}
      <tr class="task">
        <td><button type="button" class="open" aria-expanded={open === task.n} aria-controls="team-task-{task.n}"
          onclick={() => (open = open === task.n ? null : task.n)}>{task.n}. {task.title}</button></td>
        <td data-label="Member">{task.member}</td>
        <td data-label="Model" title={task.model}>{modelText(task.model)}</td>
        <td data-label="State"><span class="status-pill {WAIT_PILL[word.tone]}">{word.text}</span></td>
        <td data-label="Tokens" class="num">{tokensText(task)}</td>
        <td data-label="Waits for">{waits || 'nothing'}</td>
      </tr>
      {#if open === task.n}
        <tr class="more" id="team-task-{task.n}">
          <td colspan="6">
            <dl>
              {#if task.partial_report}<div><dt>Partial report</dt><dd class="text">{task.partial_report}</dd></div>{/if}
              <div><dt>What it was asked</dt><dd class="text">{task.brief}</dd></div>
              {#if !task.cleared}<div><dt>It is done when</dt><dd class="text">{task.done_when}</dd></div>{/if}
              <div><dt>May use</dt><dd>{task.tool_labels.join(', ') || 'nothing'}{task.role ? `, as ${task.role}` : ''}</dd></div>
              {#if task.inputs.length}<div><dt>Given</dt><dd class="files">{givenText(task.inputs, attachments)}</dd></div>{/if}
              {#if task.run_id !== null}
                <div><dt>Files</dt>
                  {#if task.files.length}<dd class="files">{#each task.files as file, i (i)}<span>{file}</span>{/each}</dd>
                  {:else}<dd>{task.files_gone ? FILES_GONE_TEXT : 'none yet'}</dd>{/if}</div>
              {/if}
              {#if notStartedText(task, ended)}<div><dt>Why not started</dt><dd>{notStartedText(task, ended)}</dd></div>{/if}
              {#if task.continues !== null}<div><dt>Redoes</dt><dd>Task {task.continues}</dd></div>{/if}
              {#if task.lost_runs > 0}<div><dt>Restart</dt><dd>{RESTARTED_TEXT}</dd></div>{/if}
              <div><dt>Messages</dt><dd>{about(task.n)} about this task</dd></div>
            </dl>
          </td>
        </tr>
      {/if}
    {/each}
  </tbody>
</table>
</div>

<style>
  .tasks { container-type: inline-size; }
  table { width: 100%; border-collapse: collapse; font-size: 0.8125rem; line-height: 1.35; }
  th { text-align: left; font-size: 0.75rem; font-weight: 600; color: var(--muted); padding: 0.4375rem 0.75rem; border-bottom: 1px solid var(--border); }
  td { padding: 0.4375rem 0.75rem; border-bottom: 1px solid var(--border); vertical-align: top; overflow-wrap: anywhere; }
  td:first-child, th:first-child { padding-left: 0.25rem; }
  td:last-child, th:last-child { padding-right: 0.25rem; }
  .task:hover td { background: var(--wash); }
  .num { text-align: right; white-space: nowrap; }
  /* The title, a name and a model keep room for a word or two; a longer word breaks. */
  .task td:first-child { min-width: 11rem; }
  .task td:is(:nth-child(2), :nth-child(3)) { min-width: 5.5rem; }
  .open { border: 0; background: none; padding: 0; font: inherit; font-weight: 500; color: var(--text); text-align: left; cursor: pointer;
    border-radius: var(--radius-sm); overflow-wrap: anywhere; }
  .open:hover { text-decoration: underline; }
  .open:focus-visible { outline: 2px solid var(--focus-ring); outline-offset: 2px; }
  .more td { background: var(--wash); padding: 0.75rem; }
  dl { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 0.625rem 1.5rem; margin: 0; }
  dt { font-size: 0.75rem; font-weight: 600; color: var(--muted); }
  dd { margin: 0.0625rem 0 0; max-width: 60ch; }
  .text { white-space: pre-line; }
  .files { display: flex; flex-direction: column; font-family: var(--font-mono); font-size: 0.78125rem; }
  @container (max-width: 46rem) {
    table, tbody, tr, td { display: block; }
    thead { display: none; }
    .task { border: 1px solid var(--border); border-radius: var(--card-radius-sm); padding: 0.375rem 0.75rem; margin-top: 0.5rem; }
    .task td { display: flex; justify-content: space-between; gap: 0.75rem; border: 0; padding: 0.125rem 0; text-align: right; white-space: normal; }
    .task td:is(:nth-child(1), :nth-child(2), :nth-child(3)) { min-width: 0; }
    .task td:first-child { text-align: left; }
    .task td[data-label]::before { content: attr(data-label); color: var(--muted); font-size: 0.75rem; flex: none; text-align: left; }
    .task:hover td { background: none; }
    .open { min-height: 2.75rem; width: 100%; }
    .more td { border: 0; border-radius: var(--card-radius-sm); margin-top: 0.25rem; }
    dl { grid-template-columns: minmax(0, 1fr); }
  }
</style>
