<script lang="ts">
  import type { GoalTarget } from '../../lib/goals';

  let { text, offered = [], targets = $bindable([]), disabled }: {
    text: string; offered?: GoalTarget[]; targets: GoalTarget[]; disabled: boolean;
  } = $props();

  function suggestions(text: string): GoalTarget[] {
    const lines: GoalTarget[] = [];
    const rules: [GoalTarget['action'], RegExp][] = [
      ['send', /\b[\w.+-]+@[\w.-]+\.[a-z]{2,}\b/gi],
      ['publish', /\b(?:publish|deploy|upload)\s+(?:to\s+)?((?:https:\/\/)?[\w.-]+\.[a-z]{2,}(?:\/[\w./-]+)?)/gi],
      ['merge', /\bmerge\s+(?:(?:into|to)\s+)?([\w.-]+\/[\w.-]+)/gi],
    ];
    for (const [action, rule] of rules) {
      for (const found of text.matchAll(rule)) {
        const where = (found[1] || found[0]).replace(/[.]+$/, '');
        if (where.length <= 180 && !where.includes('..') && !lines.some(t => t.action === action && t.where === where)) {
          lines.push({ action, where });
        }
        if (lines.length === 12) return lines;
      }
    }
    return lines;
  }

  const items = $derived([...offered, ...suggestions(text)].filter(
    (t, i, all) => all.findIndex(x => key(x) === key(t)) === i,
  ).slice(0, 12));
  let selected = $state<string[]>([]);
  const key = (t: GoalTarget) => t.action + ' ' + t.where;
  $effect(() => { targets = items.filter(t => selected.includes(key(t))); });
</script>

{#if items.length}
  <fieldset {disabled}>
    <legend>Allow for the whole goal</legend>
    {#each items as t (key(t))}
      <label>
        <input type="checkbox" bind:group={selected} value={key(t)} />
        {t.action === 'send' ? 'Send to' : t.action === 'merge' ? 'Merge into' : 'Publish to'} {t.where}
      </label>
    {/each}
    <p>Programs and tools that hide the destination follow these limits by instruction. Purchases and trades still need your approval each time.</p>
  </fieldset>
{/if}

<style>
  fieldset { margin: 1rem 0; padding: 0; border: 0; min-width: 0; font-size: .875rem; overflow-wrap: anywhere; }
  legend { padding: 0; font-weight: 600; }
  label { display: flex; align-items: center; gap: .5rem; min-height: 2.75rem; }
  p { color: var(--muted); font-size: .8125rem; line-height: 1.5; margin: .25rem 0; max-width: 70ch; }
</style>
