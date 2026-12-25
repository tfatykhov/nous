<script lang="ts">
  // F096 DataTable — a real table over record rows. `columns` is a LITERAL
  // array (schema-closed: key, label, align, secondary); `rows` resolves to
  // an array of objects. align:end right-aligns in tabular figures,
  // secondary de-emphasises a supporting column. Cells wrap — the table
  // never widens the page. No sorting/filtering/formatting: cells are shown
  // as the agent formatted them. One column may name a `range` field (F128):
  // a small strip beside its text, drawn from numbers and hidden from screen
  // readers, because the text already says the range.
  import { store } from '../store.svelte';
  import { flexGrow, omittedNote, resolveDynamic, splitTruncation, toDisplayString } from '../functions';
  import { measureWidth } from '../chartData';
  import { toneVar } from '../chart';
  import { rangeStrip } from '../rangeStrip';
  import type { Scope } from '../pointer';
  import type { A2uiComponent } from '../store.svelte';

  interface Column {
    key: string;
    label: string;
    end: boolean;
    secondary: boolean;
    range: string;
  }

  let {
    surfaceId,
    comp,
    scope = null,
  }: {
    surfaceId: string;
    comp: A2uiComponent;
    scope?: Scope | null;
    depth?: number;
    ancestors?: readonly string[];
  } = $props();

  const ctx = $derived({ dataModel: store.surfaces[surfaceId]?.dataModel ?? {}, scope });
  const columns = $derived.by((): Column[] => {
    if (!Array.isArray(comp.columns)) return [];
    return comp.columns
      .filter((c) => typeof c === 'object' && c !== null && typeof c.key === 'string' && c.key)
      .slice(0, 6)
      .map((c) => ({
        key: c.key as string,
        label: toDisplayString(c.label ?? c.key),
        end: c.align === 'end',
        secondary: c.secondary === true,
        range: typeof c.range === 'string' ? c.range : '',
      }));
  });
  // The one column with a strip: its index and the row field of its numbers.
  const ranged = $derived.by(() => {
    const at = columns.findIndex((c) => c.range && !c.end);
    return at < 0 ? null : { at, field: columns[at].range };
  });
  const split = $derived.by(() => {
    const resolved = resolveDynamic(comp.rows, ctx);
    return splitTruncation(Array.isArray(resolved) ? resolved : []);
  });
  const rows = $derived.by((): Record<string, unknown>[] => {
    return split.rows.filter((r) => typeof r === 'object' && r !== null) as Record<
      string,
      unknown
    >[];
  });
  // A live patch can change one field without replacing the row or the array.
  // Share the rendered cells with the width measurement so it tracks those fields too.
  const cells = $derived(rows.map(row => columns.map((col, j) => ({
    col,
    text: toDisplayString(row[col.key]),
    strip: ranged?.at === j ? rangeStrip(row[ranged.field]) : null,
  }))));
  const emptyText = $derived(
    typeof comp.emptyText === 'string' && comp.emptyText.trim() ? comp.emptyText : 'no rows',
  );

  // The strip stands beside the text while the whole table fits that way on
  // unbroken lines, else under it: one choice for all rows. Only a measured
  // width knows that, because it depends on the words in every column.
  let width = $state(0);
  let table: HTMLTableElement | undefined = $state();
  let beside = $state(false);
  let textWidth = $state(0);
  let fontsLoaded = $state(0);
  $effect(() => {
    if (!ranged) return;
    const again = () => (fontsLoaded += 1);
    document.fonts?.addEventListener('loadingdone', again);
    return () => document.fonts?.removeEventListener('loadingdone', again);
  });
  $effect(() => {
    void [cells, width, fontsLoaded];
    if (!table || !ranged) return;
    const room = table.parentElement!.clientWidth;
    if (!room) return;
    table.classList.add('measure');
    textWidth = Math.ceil(Math.max(0, ...[...table.querySelectorAll('.words')].map((w) => w.getBoundingClientRect().width)));
    beside = Math.ceil(table.getBoundingClientRect().width) <= room;
    table.classList.remove('measure');
  });
</script>

{#if columns.length > 0 && rows.length > 0}
  <!-- The scroll box is what keeps a wide table from widening the PAGE: cells
       wrap at word boundaries, numbers and dates never break mid-token, and
       a six-column table on a 390px phone scrolls inside its own box
       (F096 browser check: `overflow-wrap: anywhere` split "212" into
       "21/2" and dates across lines). -->
  <div class="scroll" style:flex-grow={flexGrow(comp.weight)} use:measureWidth={(w) => (width = w)}>
  <table class="dtable" class:beside bind:this={table} style:--words={ranged ? `${textWidth}px` : null}>
    <thead>
      <tr>
        <!-- Keyed by INDEX, not col.key: the grammar rejects duplicate keys at
             compose time, but the renderer never trusts its input, and Svelte's
             keyed each throws on a duplicate key in prod too — one bad table
             would take down the whole surface (the LineChart series precedent). -->
        {#each columns as col, i (i)}
          <th class:end={col.end} class:secondary={col.secondary}>{col.label}</th>
        {/each}
      </tr>
    </thead>
    <tbody>
      {#each cells as row, i (i)}
        <tr>
          {#each row as { col, text, strip }, j (j)}
            <!-- A single-token cell (a date, a count, an id) never breaks:
                 browsers treat "-" as a break opportunity, so "2026-08-31"
                 wrapped as "2026-/08-31" on a phone. Multi-word cells still
                 wrap at spaces; the scroll box takes any overflow. -->
            <td class:end={col.end} class:secondary={col.secondary} class:token={!/\s/.test(text)}>{#if strip}
              <div class="ranged">
                <span class="words">{text}</span>
                <svg class="strip" aria-hidden="true" style:--tone={strip.tone === 'neutral' ? 'var(--text)' : toneVar(strip.tone)}>
                  <rect class="track" y="6" width="100%" height="2" rx="1" />
                  <rect class="band" x="{strip.from * 100}%" y="3" height="8" rx="4" style:width="max(2px, {(strip.to - strip.from) * 100}%)" />
                  <circle class="dot" cx="{strip.dot * 100}%" cy="7" r="6" />
                </svg>
              </div>
            {:else}{text}{/if}</td>
          {/each}
        </tr>
      {/each}
    </tbody>
  </table>
  </div>
{:else if columns.length > 0 && split.omitted === null}
  <div class="empty">{emptyText}</div>
{/if}
{#if split.omitted !== null}
  <div class="omitted">{omittedNote(split.omitted)}</div>
{/if}

<style>
  .scroll {
    min-width: 0;
    max-width: 100%;
    overflow-x: auto;
  }
  .dtable {
    width: 100%;
    border-collapse: collapse;
    font-size: 0.85rem;
    table-layout: auto;
  }
  th {
    text-align: left;
    color: var(--muted);
    font-weight: 500;
    font-size: 0.74rem;
    padding: 0.35rem 0.5rem;
    border-bottom: 1px solid var(--border);
    white-space: nowrap;
  }
  td {
    padding: 0.45rem 0.5rem;
    border-bottom: 1px solid var(--border);
    vertical-align: top;
    /* Wrap at spaces only — never inside a token (a date split as "2026-/
       08-31" or a count as "21/2" misreads). The scroll box above absorbs a
       table whose unbreakable tokens do not fit the surface. */
    overflow-wrap: normal;
  }
  tr:last-child td {
    border-bottom: 0;
  }
  /* Figures and dates are single tokens: keep them whole (a broken "21/2"
     misreads as two numbers); the scroll box, not the page, takes the width. */
  th.end,
  td.end {
    text-align: right;
    font-family: var(--font-numeric);
    font-variant-numeric: tabular-nums;
    font-stretch: var(--figure-stretch);
  }
  td.end,
  td.token {
    white-space: nowrap;
  }
  td.secondary {
    color: var(--muted);
  }
  /* F128: the strip under the text, as wide as the column. Its own width is
     72px, so a column never grows for it by more than that. */
  .ranged {
    display: grid;
    gap: 0.15rem 8px;
    align-items: center;
  }
  .strip {
    box-sizing: border-box;
    width: 72px;
    min-width: min(100%, 160px);
    height: 14px;
    padding: 0 7px;
    overflow: visible;
  }
  /* Beside the text: every text gets the width of the longest, so the strips
     of all rows start and end at the same place. */
  .beside .ranged {
    grid-template-columns: minmax(max-content, var(--words)) minmax(72px, 1fr);
  }
  .dtable:global(.measure) {
    width: max-content;
  }
  .dtable:global(.measure) .ranged {
    grid-template-columns: max-content 72px;
  }
  .track {
    fill: var(--border);
  }
  .band {
    fill: var(--muted);
  }
  /* 10px across, inside a 2px ring of the card's colour. */
  .dot {
    fill: var(--tone);
    stroke: var(--surface);
    stroke-width: 2;
  }
  .empty,
  .omitted {
    color: var(--muted);
    font-size: 0.85rem;
    font-style: italic;
    padding: 0.4rem 0;
  }
  .omitted {
    font-size: 0.78rem;
  }
</style>
