<script lang="ts">
  import MarkdownInline from './MarkdownInline.svelte';
  import { parseInline, type TableBlock } from './markdown';

  let { table, plain = false }: { table: TableBlock; plain?: boolean } = $props();
</script>

<!-- A keyboard reader needs focus here to scroll a wide table with the arrow keys. -->
<!-- svelte-ignore a11y_no_noninteractive_tabindex -->
<div class="scroll" role="region" aria-label="Table in the reply" tabindex="0">
  <table>
    <thead>
      <tr>
        {#each table.header as name, i}
          <th scope="col" style:text-align={table.alignment[i]}>{#if plain}{name}{:else}<MarkdownInline nodes={parseInline(name)} />{/if}</th>
        {/each}
      </tr>
    </thead>
    <tbody>
      {#each table.cells as row}
        <tr>
          {#each row as cell, i}
            <td class:end={table.alignment[i] === 'right'} class:token={!/\s/.test(cell)} style:text-align={table.alignment[i]}>
              {#if plain}{cell}{:else}<MarkdownInline nodes={parseInline(cell)} />{/if}
            </td>
          {/each}
          {#if row.length < table.header.length}<td colspan={table.header.length - row.length}></td>{/if}
        </tr>
      {/each}
    </tbody>
  </table>
</div>

<style>
  /* The same scroll box and unbroken tokens as the catalog's DataTableView. */
  .scroll {
    min-width: 0;
    max-width: 100%;
    overflow-x: auto;
  }
  .scroll:focus-visible { outline: var(--field-focus); }
  table {
    width: 100%;
    border-collapse: collapse;
    font-size: 0.8125rem;
  }
  th, td {
    padding: 0.4375rem 0.75rem;
    border-bottom: 1px solid var(--border);
    vertical-align: top;
    overflow-wrap: normal;
  }
  th {
    color: var(--muted);
    font-size: 0.75rem;
    font-weight: 600;
  }
  td.end {
    font-family: var(--font-numeric);
    font-stretch: var(--figure-stretch);
    font-variant-numeric: tabular-nums;
  }
  td.token { white-space: nowrap; }
  tbody tr:hover { background: var(--surface-hover); }
</style>
