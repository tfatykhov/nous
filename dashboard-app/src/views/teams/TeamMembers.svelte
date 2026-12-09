<script lang="ts">
  import { WAIT_PILL, memberRows, modelText, phaseWord, type TeamAnswer } from '../../lib/teams';
  import type { GoalAttachment } from '../../lib/goals';

  // Who works in the session: the coordinator by what its chain does now, each member by its newest task.
  let { answer, attachments = [] }: { answer: TeamAnswer; attachments?: GoalAttachment[] } = $props();

  let phase = $derived(answer.coordinator ? phaseWord(answer.coordinator.phase) : null);
  let members = $derived(memberRows(answer.tasks, answer.session?.ended_at !== null, attachments));
</script>

<section class="card" aria-labelledby="team-members">
  <h3 id="team-members">Members</h3>
  <ul>
    {#if answer.coordinator && phase}
      <li>
        <span class="name"><b>Coordinator</b><span class="status-pill {WAIT_PILL[phase.tone]}">{phase.text}</span></span>
        <p>{phase.says}</p>
        <p class="more">{modelText(answer.coordinator.model)}. Plans, gives out tasks, reads what comes back.</p>
      </li>
    {/if}
    {#each members as m, i (i)}
      <li>
        <span class="name"><b>{m.name}</b><span class="status-pill {WAIT_PILL[m.tone]}">{m.word}</span></span>
        <p>{m.says}</p>
        <p class="more">{modelText(m.model)}.{m.may ? ` May: ${m.may}.` : ''}{m.given ? ` Given: ${m.given}.` : ''}</p>
      </li>
    {/each}
  </ul>
</section>

<style>
  .card { background: var(--surface); border: var(--card-border); border-radius: var(--card-radius); box-shadow: var(--card-shadow);
    padding: 1.125rem 1.25rem; margin-bottom: 1rem; min-width: 0; }
  h3 { font-size: 0.9375rem; font-weight: 650; margin: 0; }
  ul { list-style: none; margin: 0; padding: 0; }
  li { padding: 0.75rem 0; border-top: 1px solid var(--border); }
  li:first-child { border-top: 0; padding-top: 0.5rem; }
  li:last-child { padding-bottom: 0; }
  .name { display: flex; justify-content: space-between; align-items: center; gap: 0.5rem; font-size: 0.875rem; }
  .name b { font-weight: 600; overflow-wrap: anywhere; }
  p { font-size: 0.8125rem; margin: 0.125rem 0 0; overflow-wrap: anywhere; }
  .more { font-size: 0.75rem; color: var(--muted); margin-top: 0.25rem; }
</style>
